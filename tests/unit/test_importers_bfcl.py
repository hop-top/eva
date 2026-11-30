"""Tool-calling importer (bfcl): recorded upstream rows
(tests/fixtures/importers/bfcl.json), no network."""
import asyncio
import copy
import itertools
import json

import pytest
from typer.testing import CliRunner

from cli.dataset_cmd import dataset_app
from core.append_only import check
from core.dataset import EvaTestCase
from core.events import ToolCallEvent
from core.evaluators.tool_call_match import ToolCallMatchEvaluator
from core.importers import bfcl, import_source
from core.importers import sources as S
from core.importers.fetch import Fetcher, FetchError
from tests.unit.test_importers import (
    REV, TODAY, FakeFetcher, make_dataset, run, snapshot, stream,
)

GROUPS = [*bfcl.CALL_GROUPS, *bfcl.NONE_GROUPS]


def ctx_for(name="bfcl"):
    fx = FakeFetcher(name)
    return fx, S.Ctx(fx=fx, seed="0", today=TODAY, rev=REV), S.SOURCES[name]


def group_rows(fx, group):
    return fx.data[f"{bfcl.DATA}/BFCL_v4_{group}.json"]


def truth_of(fx, group, rid):
    path = f"{bfcl.DATA}/possible_answer/BFCL_v4_{group}.json"
    return next(a["ground_truth"] for a in fx.data[path] if a["id"] == rid)


def row(fx, group, rid):
    return copy.deepcopy(next(r for r in group_rows(fx, group) if r["id"] == rid))


def case_of(group, rid, **edit):
    fx, ctx, src = ctx_for()
    r = row(fx, group, rid)
    r.update(edit)
    truth = truth_of(fx, group, rid) if group in bfcl.CALL_GROUPS else None
    return bfcl.bfcl_case(ctx, src, group, r, truth)


def evaluate(case, events):
    ev = ToolCallMatchEvaluator()
    return asyncio.run(ev.evaluate("p", "r", metadata=case["metadata"], tool_events=events))


def calls_from(case):
    """The calls a perfect model would make: first accepted value, optionals omitted."""
    return [ToolCallEvent(tool_name=n, args={a: v[0] for a, v in acc.items() if "" not in v},
                          step_index=i)
            for i, c in enumerate(case["metadata"].get("expected_calls", []))
            for n, acc in [next(iter(c.items()))]]


# ---- bfcl: row -> case -----------------------------------------------------------------------

def test_bfcl_mapping_single_call():
    c, why = case_of("simple_python", "simple_python_0")
    assert why == "" and c["id"] == "bfcl-simple-python-0"
    assert c["input"] == "Find the area of a triangle with a base of 10 units and height of 5 units."
    (tool,) = c["tools"]
    assert tool["type"] == "function" and tool["function"]["name"] == "calculate_triangle_area"
    assert tool["function"]["parameters"]["type"] == "object"
    m = c["metadata"]
    assert m["call_match"] == "single" and m["group"] == "simple_python"
    assert m["expected_calls"] == [{"calculate_triangle_area":
                                    {"base": [10], "height": [5], "unit": ["units", ""]}}]
    assert m["category"] == "tool-calling" and m["licence"] == "Apache-2.0"
    assert m["origin"] == "import" and m["added"] == TODAY
    assert m["source"] == f"ShishirPatil/gorilla:simple_python#simple_python_0@{REV[:12]}"
    EvaTestCase.model_validate(c)


def test_bfcl_parallel_and_none_modes():
    c, _ = case_of("parallel_multiple", "parallel_multiple_0")
    assert c["metadata"]["call_match"] == "parallel" and len(c["metadata"]["expected_calls"]) == 2
    n, _ = case_of("irrelevance", "irrelevance_0")
    assert n["metadata"]["call_match"] == "none" and "expected_calls" not in n["metadata"]
    assert n["tools"] and n["id"] == "bfcl-irrelevance-0"


def test_bfcl_live_id_is_slugged():
    c, _ = case_of("live_multiple", "live_multiple_0-0-0")
    assert c["id"] == "bfcl-live-multiple-0-0-0"
    assert c["metadata"]["source"].split(":")[1].startswith("live_multiple#live_multiple_0-0-0@")


def test_bfcl_schema_conversion_mirrors_bfcl_type_map():
    fn = {"name": "f", "description": "d", "parameters": {"type": "dict", "properties": {
        "d": {"type": "dict", "description": "x", "properties": {"inner": {"type": "float"}}},
        "f": {"type": "float", "description": "a float"},
        "t": {"type": "tuple", "items": {"type": "integer"}, "description": "t"},
        "any": {"type": "any", "description": "a"},
        "none": {"description": "no type"},
        "odd": {"type": "Foo", "description": "o"},
        "arr": {"type": "array", "items": {"type": "dict", "properties": {"k": {"type": "bool"}}}},
        "mat": {"type": "array", "items": {"type": "array", "items": {"type": "float"}}},
        "bare": {"type": "array", "items": {}},
    }, "required": ["f"]}}
    (tool,) = bfcl.openai_tools([fn])
    p = tool["function"]["parameters"]
    assert p["type"] == "object" and p["required"] == ["f"]
    props = p["properties"]
    assert props["d"]["type"] == "object" and props["d"]["properties"]["inner"]["type"] == "number"
    assert props["f"] == {"type": "number", "format": "float",
                          "description": "a float This is a float type value."}
    assert props["t"]["type"] == "array" and props["t"]["items"]["type"] == "integer"
    assert props["any"]["type"] == "string" and props["none"]["type"] == "string"
    assert props["odd"]["type"] == "string"
    assert props["arr"]["items"]["type"] == "object"
    assert props["arr"]["items"]["properties"]["k"]["type"] == "boolean"
    assert props["mat"]["items"]["items"]["type"] == "number"
    assert props["bare"]["items"]["type"] == "string"
    assert fn["parameters"]["type"] == "dict"          # the input is not mutated


def test_bfcl_every_fixture_tool_is_valid_json_schema_types():
    allowed = {"object", "string", "number", "integer", "boolean", "array"}

    def walk(node):
        if isinstance(node, dict):
            if isinstance(node.get("type"), str):   # a property may itself be named "type"
                assert node["type"] in allowed, node
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    cases = list(stream("bfcl"))
    assert cases
    for c in cases:
        for t in c["tools"]:
            walk(t["function"]["parameters"])


def test_bfcl_dotted_names_rewritten_in_tools_and_expected_calls():
    c, _ = case_of("multiple", "multiple_0")
    names = [t["function"]["name"] for t in c["tools"]]
    assert "triangle_properties_get" in names and not any("." in n for n in names)
    (call,) = c["metadata"]["expected_calls"]
    assert list(call) == ["triangle_properties_get"]
    assert evaluate(c, calls_from(c)).value == 1.0


@pytest.mark.parametrize("names", [["a.b", "a_b"], ["f", "f"], ["has space"], ["x" * 65], [""]])
def test_bfcl_colliding_or_invalid_names_skip_the_row(names):
    fx, _, _ = ctx_for()
    r = row(fx, "irrelevance", "irrelevance_0")
    base = r["function"][0]
    r["function"] = [dict(copy.deepcopy(base), name=n) for n in names]
    c, why = bfcl.bfcl_case(S.Ctx(fx=fx, seed="0", today=TODAY, rev=REV), S.SOURCES["bfcl"],
                            "irrelevance", r, None)
    assert c is None and "name" in why


def test_bfcl_rows_that_eva_cannot_carry_are_skipped():
    msg = {"role": "user", "content": "hi"}
    for q, label in [
        ([[msg], [msg]], "two turns"),
        ([[{"role": "system", "content": "s"}, msg]], "system message"),
        ([[msg, {"role": "assistant", "content": "a"}, msg]], "several messages"),
        ([[{"role": "assistant", "content": "a"}]], "no user message"),
        ([], "empty"),
    ]:
        c, why = case_of("irrelevance", "irrelevance_0", question=q)
        assert c is None and why, label
    c, why = case_of("irrelevance", "irrelevance_0", function=[])
    assert c is None and "function" in why


def test_bfcl_fixture_has_rows_skipped_for_their_messages_and_functions():
    fx, ctx, src = ctx_for()
    skipped = [r["id"] for g in GROUPS for r in group_rows(fx, g)
               if bfcl.bfcl_case(ctx, src, g, r,
                                 truth_of(fx, g, r["id"]) if g in bfcl.CALL_GROUPS else None)[0] is None]
    assert len(skipped) >= 3
    ids = {c["id"] for c in stream("bfcl")}
    assert not any(s.replace("_", "-").join(["bfcl-", ""]) in ids for s in skipped)


# ---- bfcl: verify ----------------------------------------------------------------------------

def test_bfcl_nested_object_ground_truth_is_dropped_by_verify():
    # possible_answer lists alternatives per key of an object argument; eva's
    # comparison reads an object as the literal value, so a perfect answer fails.
    c, _ = case_of("simple_python", "simple_python_260")
    assert c is not None and bfcl.check_case(c) is not None
    assert "bfcl-simple-python-260" not in {x["id"] for x in stream("bfcl")}


def test_bfcl_check_case_guards_the_conversion():
    c, _ = case_of("simple_python", "simple_python_0")
    assert bfcl.check_case(c) is None
    gone = copy.deepcopy(c)
    gone["metadata"]["expected_calls"][0] = {"renamed": {"base": [1]}}
    assert "not among the tools" in bfcl.check_case(gone)
    stray = copy.deepcopy(c)
    stray["metadata"]["expected_calls"][0]["calculate_triangle_area"]["depth"] = [2]
    assert "depth" in bfcl.check_case(stray)
    wrong = copy.deepcopy(c)
    wrong["metadata"]["call_match"] = "none"
    assert bfcl.check_case(wrong) is not None


def test_bfcl_stream_admits_only_cases_that_pass_check(monkeypatch):
    seen = []

    def reject_first(case):
        seen.append(case["id"])
        return "nope" if len(seen) == 1 else None

    monkeypatch.setattr(bfcl, "check_case", reject_first)
    ids = {c["id"] for c in stream("bfcl")}
    assert seen[0] not in ids and len(ids) == len(seen) - 1


@pytest.mark.parametrize("group", GROUPS)
def test_bfcl_a_perfect_run_scores_one_and_a_silent_or_wrong_one_zero(group):
    cases = [c for c in stream("bfcl") if c["metadata"]["group"] == group]
    assert cases
    for c in cases:
        assert evaluate(c, calls_from(c)).value == 1.0, c["id"]
        if c["metadata"]["call_match"] == "none":
            assert evaluate(c, [ToolCallEvent(tool_name="x", args={}, step_index=0)]).value == 0.0
        else:
            assert evaluate(c, []).value == 0.0


def test_bfcl_modes_coexist_in_one_dataset_evaluator():
    modes = {c["metadata"]["call_match"] for c in stream("bfcl")}
    assert modes == {"single", "parallel", "none"}


# ---- sampling --------------------------------------------------------------------------------

def test_bfcl_round_robin_over_the_six_groups():
    first = [c["metadata"]["group"] for c in itertools.islice(stream("bfcl"), 6)]
    assert sorted(first) == sorted(GROUPS)
    twelve = [c["metadata"]["group"] for c in itertools.islice(stream("bfcl"), 12)]
    assert all(twelve.count(g) == 2 for g in GROUPS)


@pytest.mark.parametrize("name", ["bfcl"])
def test_order_is_seeded_and_independent_of_n(name):
    full = [c["id"] for c in stream(name)]
    assert [c["id"] for c in itertools.islice(stream(name), 3)] == full[:3]
    assert [c["id"] for c in stream(name)] == full
    assert [c["id"] for c in stream(name, "other")] != full or len(full) < 3
    assert sorted(c["id"] for c in stream(name, "other")) == sorted(full)


def test_bfcl_reads_the_pinned_revision_and_both_files_per_call_group():
    fx = FakeFetcher("bfcl")
    paths = []
    orig = fx.raw_jsonl
    fx.raw_jsonl = lambda repo, rev, path: (paths.append((repo, rev, path)), orig(repo, rev, path))[1]
    list(stream("bfcl", fx=fx))
    assert {r for r, _, _ in paths} == {"ShishirPatil/gorilla"} and {v for _, v, _ in paths} == {REV}
    assert len(paths) == 10 and len({p for _, _, p in paths}) == 10


@pytest.mark.parametrize("name", ["bfcl"])
def test_import_check_larger_sample_appends_and_reimport_is_noop(tmp_path, name):
    d = make_dataset(tmp_path)
    first = run(name, d, 2)
    assert len(first.added) == 2 and check(d).ok
    before = (d / f"{name}.jsonl").read_text().splitlines()
    second = run(name, d, 4)
    after = (d / f"{name}.jsonl").read_text().splitlines()
    assert len(second.added) == 2 and len(second.skipped) == 2 and after[:2] == before
    snap = snapshot(d)
    again = import_source(name, d, 4, "0", "2027-01-01", fx=FakeFetcher(name))
    assert again.added == [] and len(again.skipped) == 4 and not again.problems
    assert snapshot(d) == snap


def test_bfcl_dry_run_writes_nothing_and_cases_load(tmp_path):
    d = make_dataset(tmp_path)
    snap = snapshot(d)
    res = run("bfcl", d, 6, dry_run=True)
    assert len(res.added) == 6 and snapshot(d) == snap
    run("bfcl", d, 6)
    for line in (d / "bfcl.jsonl").read_text().splitlines():
        EvaTestCase.model_validate(json.loads(line))


def test_bfcl_provenance_on_every_case():
    for c in stream("bfcl"):
        m = c["metadata"]
        assert m["licence"] == "Apache-2.0" and m["category"] == "tool-calling"
        assert m["origin"] == "import" and m["source"].startswith("ShishirPatil/gorilla:")
        assert m["source"].endswith(f"@{REV[:12]}")


def test_bfcl_fetch_failure_writes_nothing(tmp_path):
    class Down(FakeFetcher):
        def raw_jsonl(self, *a):
            raise FetchError("boom")

    d = make_dataset(tmp_path)
    snap = snapshot(d)
    with pytest.raises(FetchError):
        run("bfcl", d, 6, fx=Down("bfcl"))
    assert snapshot(d) == snap


def test_fetcher_raw_jsonl_reads_lines_and_names_a_bad_one(monkeypatch):
    class R:
        def __init__(self, body): self.body = body
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return self.body

    body = '{"a": 1}\n\n{"a": 2}\n'
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=0: R(body.encode()))
    fx = Fetcher(delay=0, sleep=lambda s: None)
    assert fx.raw_jsonl("o/r", REV, "p.json") == [{"a": 1}, {"a": 2}]
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=0: R(b'{"a": 1}\nnope\n'))
    with pytest.raises(FetchError, match="line 2"):
        fx.raw_jsonl("o/r", REV, "p.json")


# ---- CLI -------------------------------------------------------------------------------------

def test_cli_help_lists_every_source():
    out = CliRunner().invoke(dataset_app, ["import", "--help"]).output
    for name in S.SOURCES:
        if name != "zebralogic":
            assert name in out, name


def test_cli_imports_bfcl_as_json(tmp_path, monkeypatch):
    from core import importers
    monkeypatch.setattr(importers, "Fetcher", lambda: FakeFetcher("bfcl"))
    d = make_dataset(tmp_path)
    r = CliRunner().invoke(dataset_app, ["import", "bfcl", "--into", str(d), "--n", "6",
                                         "--format", "json"])
    assert r.exit_code == 0, r.output
    out = json.loads(r.stdout)
    assert out["ok"] and len(out["added"]) == 6 and out["revision"] == REV
