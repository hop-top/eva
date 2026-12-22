"""call_rules any_of: one check that passes when one whole alternative holds."""
import pytest

from tests.unit.test_call_rules import checks, facets, score

REFUND_OR_RETURN = {"any_of": [[
    {"required": ["refund"]},
    {"required": ["start_return", "send_replacement"]},
]]}


@pytest.mark.asyncio
@pytest.mark.parametrize("calls", [
    ("refund",),
    ("start_return", "send_replacement"),
    ("refund", "start_return", "send_replacement"),  # inclusive: several may hold
])
async def test_passes_when_an_alternative_holds(calls):
    s = await score(REFUND_OR_RETURN, *calls)
    assert s.value == 1.0 and s.reason is None
    assert checks(s) == {"any_of:1": True}


@pytest.mark.asyncio
async def test_half_of_an_alternative_is_not_enough():
    s = await score(REFUND_OR_RETURN, "start_return")
    assert s.value == 0.0
    assert "no alternative of any_of group 1 holds" in s.reason
    assert "(1) required tool 'refund' was never called" in s.reason
    assert "(2) required tool 'send_replacement' was never called" in s.reason
    assert "'start_return'" not in s.reason


@pytest.mark.asyncio
async def test_halves_of_two_alternatives_do_not_combine():
    rules = {"any_of": [[{"required": ["a", "b"]}, {"required": ["c", "d"]}]]}
    assert (await score(rules, "a", "d")).value == 0.0


@pytest.mark.asyncio
async def test_act_or_ask_first_without_writing():
    rules = {"any_of": [[{"required": ["cancel"]}, {"forbidden": ["cancel", "refund"]}]]}
    assert (await score(rules, "cancel")).value == 1.0
    assert (await score(rules)).value == 1.0
    assert (await score(rules, "lookup")).value == 1.0
    assert (await score(rules, "refund")).value == 0.0


@pytest.mark.asyncio
async def test_alternatives_take_every_other_rule_kind():
    def args(v):
        return {"args": [{"tool": "book", "arg": "day", "contains": [v]}]}
    rules = {"any_of": [[
        {**args("monday"), "before": [["look", "book"]], "last": "book"},
        {**args("friday"), "max_calls": 1, "counts": [{"tool": "book", "max": 1}],
         "allowed": ["book"]},
    ]]}
    assert (await score(rules, "look", ("book", {"day": "Monday"}))).value == 1.0
    assert (await score(rules, ("book", {"day": "Friday"}))).value == 1.0
    assert (await score(rules, "look", ("book", {"day": "Friday"}))).value == 0.0
    bad = await score(rules, ("book", {"day": "Friday"}), ("book", {"day": "Friday"}))
    assert bad.value == 0.0
    assert bad.reason.endswith("(2) 2 calls, budget is 1, 'book' called 2 time(s), at most 1 allowed")


@pytest.mark.asyncio
async def test_each_group_is_one_check_beside_the_other_rules():
    rules = {"required": ["look"], "any_of": [
        [{"required": ["a"]}, {"required": ["b"]}],
        [{"required": ["c"]}, {"required": ["d"]}],
    ]}
    s = await score(rules, "look", "b")
    assert checks(s) == {"required:look": True, "any_of:1": True, "any_of:2": False}
    assert s.value == pytest.approx(2 / 3)


@pytest.mark.asyncio
async def test_facet_is_the_shared_one_else_completeness():
    def arg(v):
        return {"args": [{"tool": "t", "arg": "x", "contains": [v]}]}
    same = {"any_of": [[arg("a"), arg("b")]]}
    assert facets(await score(same, ("t", {"x": "b"}))) == {"data_flow": "1/1"}
    assert facets(await score(same, ("t", {"x": "z"}))) == {"data_flow": "0/1"}
    mixed = {"any_of": [[{"required": ["a"]}, {"max_calls": 0}]]}
    assert facets(await score(mixed, "b")) == {"completeness": "0/1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("bounds, facet", [
    ({"max": 0}, "efficiency"), ({"min": 3}, "completeness"),
    ({"min": 3, "max": 4}, "completeness"),
])
async def test_counts_in_a_group_takes_the_facet_of_its_bound(bounds, facet):
    entry = {"counts": [{"tool": "a", **bounds}]}
    other = {"max_calls": 0} if facet == "efficiency" else {"required": ["z"]}
    s = await score({"any_of": [[entry, other]]}, "a", "b")
    assert facets(s) == {facet: "0/1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("value, text", [
    ({"required": ["a"]}, "any_of must be a list of groups"),
    ([], "any_of must be a list of groups"),
    ([{"required": ["a"]}], "any_of group 1 must be a list of two or more"),
    ([[]], "any_of group 1 must be a list of two or more"),
    ([[{"required": ["a"]}]], "any_of group 1 must be a list of two or more"),
    ([[{"required": ["a"]}, "b"]], "any_of group 1, alternative 2: call_rules must be a mapping"),
    ([[{"required": ["a"]}, {}]], "any_of group 1, alternative 2: call_rules has no checks"),
    ([[{"required": ["a"]}, {"bogus": 1}]], "alternative 2: unknown key 'bogus'"),
    ([[{"required": ["a"]}, {"any_of": [[{"last": "a"}, {"last": "b"}]]}]],
     "alternative 2: any_of cannot be nested"),
])
async def test_malformed_groups_are_errors_even_when_another_alternative_holds(value, text):
    s = await score({"any_of": value}, "a")
    assert s.value == 0.0
    assert s.reason.startswith("call_rules: error:") and text in s.reason
