"""call_rules: deterministic rules over the tool-call log."""
import pytest

from core.evaluators import EVALUATOR_REGISTRY
from core.evaluators.call_rules import CallRulesEvaluator
from core.events import ToolCallEvent


def log(*calls):
    out = []
    for i, c in enumerate(calls):
        name, args = (c, {}) if isinstance(c, str) else c
        out.append(ToolCallEvent(tool_name=name, args=args, step_index=i))
    return out


async def score(rules, *calls, ev=None):
    ev = ev or CallRulesEvaluator()
    return await ev.evaluate(
        "q", "resp", metadata={"call_rules": rules}, tool_events=log(*calls))


def facets(s):
    return {k: f"{v['satisfied']}/{v['total']}" for k, v in s.metadata["facets"].items()}


def checks(s):
    return {c["check"]: c["ok"] for c in s.metadata["checks"]}


def test_registered():
    assert EVALUATOR_REGISTRY["call_rules"] is CallRulesEvaluator


# ---------------- required / forbidden / allowed ----------------

@pytest.mark.asyncio
async def test_required_satisfied_and_violated():
    ok = await score({"required": ["a", "b"]}, "a", "b", "a")
    assert ok.value == 1.0 and ok.reason is None
    bad = await score({"required": ["a", "b"]}, "a")
    assert bad.value == 0.5
    assert "required tool 'b' was never called" in bad.reason
    assert checks(bad) == {"required:a": True, "required:b": False}


@pytest.mark.asyncio
async def test_forbidden_satisfied_and_violated_with_call_numbers():
    assert (await score({"forbidden": ["push"]}, "a", "b")).value == 1.0
    bad = await score({"forbidden": ["push", "rm"]}, "a", "push", "b", "push")
    assert bad.value == 0.5
    assert "forbidden tool 'push' called (call 2, call 4)" in bad.reason


@pytest.mark.asyncio
async def test_allowed_is_one_check_and_flags_every_outside_call():
    ok = await score({"allowed": ["a", "b"]}, "a", "b")
    assert ok.value == 1.0
    bad = await score({"allowed": ["a"]}, "a", "x", "y")
    assert bad.value == 0.0 and len(bad.metadata["checks"]) == 1
    assert "call 2 (x)" in bad.reason and "call 3 (y)" in bad.reason


@pytest.mark.asyncio
async def test_empty_required_and_allowed_means_call_nothing():
    rules = {"required": [], "allowed": []}
    assert (await score(rules)).value == 1.0
    bad = await score(rules, "a")
    assert bad.value == 0.0 and "call 1 (a)" in bad.reason


# ---------------- before / last / max_calls ----------------

@pytest.mark.asyncio
async def test_before_pair_every_second_call_needs_an_earlier_first():
    rules = {"before": [["read", "test"], ["test", "commit"]]}
    assert (await score(rules, "read", "test", "commit")).value == 1.0
    assert (await score(rules, "read")).value == 1.0  # second tool never called: nothing to order
    bad = await score(rules, "test", "read", "commit")
    assert bad.value == 0.5
    assert "call 1 (test) came before any call to 'read'" in bad.reason
    assert checks(bad) == {"before:read>test": False, "before:test>commit": True}


@pytest.mark.asyncio
async def test_before_catches_a_later_repeat_without_an_earlier_first():
    bad = await score({"before": [["a", "b"]]}, "b", "a", "b")
    assert bad.value == 0.0 and "call 1 (b)" in bad.reason


@pytest.mark.asyncio
async def test_before_chain_needs_the_earlier_tools_in_that_order():
    rules = {"before": [["wait", "check", "act"]]}
    assert (await score(rules, "check", "wait", "check", "act", "report")).value == 1.0
    assert (await score(rules, "wait", "note", "check", "act", "act")).value == 1.0
    assert (await score(rules, "wait", "check")).value == 1.0  # last tool never called
    bad = await score(rules, "check", "wait", "act")
    assert bad.value == 0.0
    assert "call 3 (act) came before 'wait', then 'check'" in bad.reason
    assert checks(bad) == {"before:wait>check>act": False}
    early = await score(rules, "act", "wait", "check", "act")
    assert early.value == 0.0 and "call 1 (act)" in early.reason and "call 4" not in early.reason


@pytest.mark.asyncio
async def test_before_chain_may_repeat_an_earlier_tool():
    rules = {"before": [["check", "fix", "check", "ship"]]}
    assert (await score(rules, "check", "fix", "check", "ship")).value == 1.0
    assert (await score(rules, "check", "fix", "ship")).value == 0.0


@pytest.mark.asyncio
async def test_last_call_must_be_the_named_tool():
    assert (await score({"last": "commit"}, "a", "commit")).value == 1.0
    bad = await score({"last": "commit"}, "commit", "a")
    assert bad.value == 0.0 and "last call is 'a' (call 2), expected 'commit'" in bad.reason
    none = await score({"last": "commit"})
    assert none.value == 0.0 and "no call was made" in none.reason


@pytest.mark.asyncio
async def test_max_calls_budget():
    assert (await score({"max_calls": 2}, "a", "b")).value == 1.0
    bad = await score({"max_calls": 2}, "a", "b", "c")
    assert bad.value == 0.0 and "3 calls, budget is 2" in bad.reason


# ---------------- args ----------------

@pytest.mark.asyncio
async def test_args_contains_all_strings_in_one_call_case_insensitive():
    rule = {"args": [{"tool": "commit", "arg": "message", "contains": ["fix", "rounding"]}]}
    ok = await score(rule, ("commit", {"message": "Fix the ROUNDING bug"}))
    assert ok.value == 1.0
    split = await score(rule, ("commit", {"message": "fix"}), ("commit", {"message": "rounding"}))
    assert split.value == 0.0
    nocall = await score(rule, "a")
    assert nocall.value == 0.0 and "no call to 'commit'" in nocall.reason
    nonstr = await score(rule, ("commit", {"message": 5}))
    assert nonstr.value == 0.0


@pytest.mark.asyncio
async def test_args_one_of_compares_like_tool_call_match():
    rule = {"args": [{"tool": "deploy", "arg": "ticket", "one_of": ["K-17", 4]}]}
    assert (await score(rule, ("deploy", {"ticket": "x"}), ("deploy", {"ticket": "K-17"}))).value == 1.0
    assert (await score(rule, ("deploy", {"ticket": 4}))).value == 1.0
    assert (await score(rule, ("deploy", {"ticket": "k-17"}))).value == 0.0  # case-sensitive
    bad = await score(rule, ("deploy", {"ticket": "K-18"}))
    assert bad.value == 0.0 and "one of" in bad.reason and "K-18" in bad.reason


@pytest.mark.asyncio
async def test_args_not_contains_no_call_may_have_the_substring():
    rule = {"args": [{"tool": "send_message", "arg": "body", "not_contains": ["approved"]}]}
    assert (await score(rule, ("send_message", {"body": "hello"}))).value == 1.0
    assert (await score(rule, "a")).value == 1.0  # tool never called
    bad = await score(rule, ("send_message", {"body": "hi"}), ("send_message", {"body": "User APPROVED it"}))
    assert bad.value == 0.0 and "call 2" in bad.reason and "approved" in bad.reason


@pytest.mark.asyncio
async def test_args_entry_with_several_constraints_is_one_check():
    rule = {"args": [{"tool": "t", "arg": "x", "contains": ["a"], "not_contains": ["z"]}]}
    s = await score(rule, ("t", {"x": "az"}))
    assert s.value == 0.0 and len(s.metadata["checks"]) == 1


# ---------------- counts ----------------

COUNTS = {"counts": [{"tool": "check", "min": 2}, {"tool": "msg", "max": 1},
                     {"tool": "wait", "min": 1, "max": 2}]}


@pytest.mark.asyncio
async def test_counts_satisfied():
    s = await score(COUNTS, "check", "wait", "check", "msg")
    assert s.value == 1.0
    assert facets(s) == {"completeness": "3/3"}  # a passing entry counts under completeness


@pytest.mark.asyncio
async def test_counts_below_min_is_completeness():
    s = await score({"counts": [{"tool": "check", "min": 2}]}, "check")
    assert s.value == 0.0 and "'check' called 1 time(s), at least 2 required" in s.reason
    assert facets(s) == {"completeness": "0/1"}


@pytest.mark.asyncio
async def test_counts_above_max_is_efficiency():
    s = await score({"counts": [{"tool": "msg", "max": 1}]}, "msg", "msg")
    assert s.value == 0.0 and "'msg' called 2 time(s), at most 1 allowed" in s.reason
    assert facets(s) == {"efficiency": "0/1"}


@pytest.mark.asyncio
async def test_counts_with_both_bounds_reports_the_failed_bound():
    low = await score({"counts": [{"tool": "w", "min": 1, "max": 2}]})
    assert facets(low) == {"completeness": "0/1"}
    high = await score({"counts": [{"tool": "w", "min": 1, "max": 2}]}, "w", "w", "w")
    assert facets(high) == {"efficiency": "0/1"}


@pytest.mark.asyncio
async def test_counts_zero_max_means_never():
    s = await score({"counts": [{"tool": "x", "max": 0}]}, "x")
    assert s.value == 0.0


# ---------------- facets, score metadata ----------------

@pytest.mark.asyncio
async def test_facet_summary_and_metadata_shape():
    rules = {
        "required": ["a", "z"], "forbidden": ["f"], "allowed": ["a", "b"],
        "before": [["a", "b"]], "last": "b", "max_calls": 5,
        "args": [{"tool": "a", "arg": "k", "contains": ["v"]}],
    }
    s = await score(rules, ("a", {"k": "v"}), "b")
    assert facets(s) == {
        "selection": "1/1", "completeness": "1/2", "guards": "1/1",
        "order": "2/2", "data_flow": "1/1", "efficiency": "1/1"}
    assert s.metadata["satisfied"] == 7 and s.metadata["total"] == 8
    assert s.metadata["calls"] == 2
    assert s.value == pytest.approx(7 / 8)
    c = {x["check"]: x for x in s.metadata["checks"]}
    assert c["required:z"]["ok"] is False and c["required:z"]["facet"] == "completeness"
    assert c["required:z"]["detail"]


@pytest.mark.asyncio
async def test_reason_lists_every_violation():
    s = await score({"required": ["x", "y"], "forbidden": ["a"]}, "a")
    assert "'x'" in s.reason and "'y'" in s.reason and "'a'" in s.reason


@pytest.mark.asyncio
async def test_rules_may_name_tools_not_offered_to_the_case():
    # no tools in context at all: names are just strings
    s = await score({"forbidden": ["force_push"]}, "commit")
    assert s.value == 1.0


@pytest.mark.asyncio
async def test_single_step_and_multi_step_logs_are_the_same_shape():
    one = [ToolCallEvent("a", {}, step_index=0), ToolCallEvent("b", {}, step_index=1)]
    multi = [ToolCallEvent("a", {}, step_index=0, turn_index=0),
             ToolCallEvent("b", {}, step_index=1, turn_index=1, result="r")]
    for events in (one, multi):
        s = await CallRulesEvaluator().evaluate(
            "q", "r", metadata={"call_rules": {"before": [["a", "b"]], "last": "b"}},
            tool_events=events)
        assert s.value == 1.0


# ---------------- malformed, not applicable, contract ----------------

@pytest.mark.asyncio
@pytest.mark.parametrize("rules, text", [
    ({"bogus": 1}, "bogus"),
    ({"required": "a"}, "required"),
    ({"required": [1]}, "required"),
    ({"forbidden": [""]}, "forbidden"),
    ({"allowed": None}, "allowed"),
    ({"before": [["a"]]}, "before"),
    ({"before": [["a", 2]]}, "before"),
    ({"before": [["a", "a"]]}, "last tool"),  # its first call could never satisfy the rule
    ({"before": [["check", "fix", "check"]]}, "last tool"),
    ({"before": ["ab"]}, "before"),
    ({"max_calls": -1}, "max_calls"),
    ({"max_calls": True}, "max_calls"),
    ({"last": 3}, "last"),
    ({"args": [{"tool": "t", "arg": "x"}]}, "contains"),
    ({"args": [{"tool": "t", "arg": "x", "contains": ["a"], "extra": 1}]}, "extra"),
    ({"args": [{"tool": "t", "contains": ["a"]}]}, "arg"),
    ({"args": [{"tool": "t", "arg": "x", "contains": "a"}]}, "contains"),
    ({"args": [{"tool": "t", "arg": "x", "one_of": []}]}, "one_of"),
    ({"args": "nope"}, "args"),
    ({"counts": [{"tool": "t"}]}, "min"),
    ({"counts": [{"tool": "t", "min": -1}]}, "min"),
    ({"counts": [{"tool": "t", "min": 3, "max": 2}]}, "min"),
    ({"counts": [{"tool": "t", "min": 1.5}]}, "min"),
    ({"counts": [{"tool": "t", "min": 1, "huh": 1}]}, "huh"),
    ({"counts": [{"min": 1}]}, "tool"),
    ({"counts": {"tool": "t"}}, "counts"),
    ({}, "no checks"),
    ({"required": []}, "no checks"),
    ("required: a", "mapping"),
])
async def test_malformed_rules_score_zero_with_an_error_reason(rules, text):
    s = await score(rules, "a")
    assert s.value == 0.0
    assert s.reason.startswith("call_rules: error:") and text in s.reason


@pytest.mark.asyncio
async def test_no_call_rules_is_not_applicable():
    ev = CallRulesEvaluator()
    assert await ev.evaluate("q", "r", metadata={}, tool_events=[]) is None
    assert await ev.evaluate("q", "r", tool_events=[]) is None
    assert await ev.evaluate("q", "r", metadata={"call_rules": None}) is None


def test_contract_mode_has_no_case_and_no_log():
    s = CallRulesEvaluator().run("text")
    assert s.value == 0.0 and "call_rules" in s.reason


def test_bad_threshold_is_a_config_error():
    with pytest.raises(ValueError, match="threshold"):
        CallRulesEvaluator(threshold=5)
