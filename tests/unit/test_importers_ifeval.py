"""Instruction-following importers (ifeval, ifbench): recorded upstream rows
(tests/fixtures/importers/{ifeval,ifbench}.json), no network. Checking a case
needs the ``ifeval`` extra (the verifier registry; not the nltk data); those
tests skip without it."""
import copy
import dataclasses
import importlib.util
import itertools
import json
import sys

import pytest
from typer.testing import CliRunner

from cli.dataset_cmd import dataset_app
from core.append_only import check
from core.dataset import EvaTestCase
from core.importers import ImportRefused, ifsets, import_source
from core.importers import sources as S
from tests.unit.test_importers import (
    REV, TODAY, FakeFetcher, make_dataset, run, snapshot, stream,
)

EXTRA = all(importlib.util.find_spec(m) for m in
            ("nltk", "langdetect", "emoji", "syllapy", "immutabledict"))
needs_extra = pytest.mark.skipif(not EXTRA, reason="extra 'ifeval' not installed")


def ctx_for(name):
    fx = FakeFetcher(name)
    return fx, S.Ctx(fx=fx, seed="0", today=TODAY, rev=REV), S.SOURCES[name]


# ---- ifeval / ifbench ------------------------------------------------------------------------

def test_ifeval_mapping_drops_null_kwargs():
    fx, ctx, src = ctx_for("ifeval")
    r = fx.data["default/train"][0]
    c = ifsets.ifsets_case(ctx, src, "ifeval", r)
    assert c["id"] == "ifeval-1000" and c["input"] == r["prompt"]
    m = c["metadata"]
    assert m["instruction_id_list"] == r["instruction_id_list"]
    assert len(m["kwargs"]) == len(m["instruction_id_list"])
    assert m["kwargs"][0] == {} and m["kwargs"][1] == {"num_highlights": 3}
    assert m["category"] == "instruction-following" and m["licence"] == "Apache-2.0"
    assert m["source"] == f"google/IFEval:train#1000@{REV[:12]}"
    assert "expected_output" not in c


def test_ifbench_integral_floats_become_ints_and_ids_are_prefixed():
    fx, ctx, _ = ctx_for("ifbench")
    src = dataclasses.replace(S.SOURCES["ifbench"], licence="ODC-BY-1.0")
    r = copy.deepcopy(next(x for x in fx.data["default/train"] if x["key"] == "17"))
    for kw in r["kwargs"]:
        if kw["N"] is None and kw.get("small_n") is None:
            continue
    r["kwargs"][0]["N"] = 3.0
    r["kwargs"][0]["percentage"] = 12.5
    c = ifsets.ifsets_case(ctx, src, "ifbench", r)
    assert c["id"] == "ifbench-17"
    kw = c["metadata"]["kwargs"][0]
    assert kw["N"] == 3 and isinstance(kw["N"], int) and kw["percentage"] == 12.5
    assert None not in kw.values()
    assert c["metadata"]["source"].startswith("allenai/IFBench_test:train#17@")


@pytest.mark.parametrize("bad", [
    {"instruction_id_list": [], "kwargs": []},
    {"kwargs": [{}, {}]},
    {"instruction_id_list": None},
    {"prompt": None},
])
def test_ifsets_malformed_rows_are_skipped(bad):
    fx, ctx, src = ctx_for("ifeval")
    r = dict(copy.deepcopy(fx.data["default/train"][1]), **bad)
    assert ifsets.ifsets_case(ctx, src, "ifeval", r) is None


@needs_extra
def test_ifeval_check_case_accepts_the_fixture_rows():
    fx, ctx, src = ctx_for("ifeval")
    for r in fx.data["default/train"]:
        assert ifsets.check_case(ifsets.ifsets_case(ctx, src, "ifeval", r)) is None, r["key"]


@needs_extra
def test_ifeval_check_case_rejects_unknown_ids_and_bad_kwargs():
    fx, ctx, src = ctx_for("ifeval")
    base = ifsets.ifsets_case(ctx, src, "ifeval", fx.data["default/train"][0])
    unknown = copy.deepcopy(base)
    unknown["metadata"]["instruction_id_list"][0] = "made:up_id"
    assert "unknown instruction id" in ifsets.check_case(unknown)
    bad = copy.deepcopy(base)
    i = bad["metadata"]["instruction_id_list"].index("length_constraints:number_words")
    bad["metadata"]["kwargs"][i] = {"num_words": 300, "relation": "about"}
    assert "length_constraints:number_words" in ifsets.check_case(bad)


@needs_extra
def test_ifeval_check_case_passes_the_prompt_to_prompt_dependent_verifiers():
    fx, ctx, src = ctx_for("ifeval")
    r = next(x for x in fx.data["default/train"] if "combination:repeat_prompt" in x["instruction_id_list"])
    c = ifsets.ifsets_case(ctx, src, "ifeval", r)
    assert ifsets.check_case(c) is None
    c["metadata"]["kwargs"] = [{} for _ in c["metadata"]["kwargs"]]   # the verifier needs its kwargs
    assert "prompt_to_repeat" in ifsets.check_case(c)


@needs_extra
def test_ifeval_stream_drops_rows_that_fail_the_check():
    fx = FakeFetcher("ifeval")
    n = len(fx.data["default/train"])
    fx.data["default/train"][0]["instruction_id_list"][0] = "made:up_id"
    ids = {c["id"] for c in stream("ifeval", fx=fx)}
    assert len(ids) == n - 1 and "ifeval-1000" not in ids


@needs_extra
def test_ifeval_import_end_to_end_and_cases_score_with_the_evaluator(tmp_path):
    from core.evaluators.ifeval_check import IfevalCheckEvaluator
    d = make_dataset(tmp_path)
    run("ifeval", d, 5)
    for line in (d / "ifeval.jsonl").read_text().splitlines():
        c = json.loads(line)
        EvaTestCase.model_validate(c)
        score = IfevalCheckEvaluator().run_case("", c)
        assert score is not None and "unknown instruction" not in (score.reason or "")


def test_ifbench_is_refused_while_its_card_has_no_licence_tag(tmp_path):
    d = make_dataset(tmp_path)
    fx = FakeFetcher("ifbench")
    with pytest.raises(ImportRefused, match="licence"):
        import_source("ifbench", d, 3, "0", TODAY, fx=fx)
    assert fx.calls == 0 and snapshot(d) == {"dataset.yaml": (d / "dataset.yaml").read_bytes()}
    assert S.SOURCES["ifbench"].licence is None and S.SOURCES["ifbench"].stream is not None


@needs_extra
def test_ifbench_stream_works_once_a_licence_is_set(tmp_path, monkeypatch):
    src = dataclasses.replace(S.SOURCES["ifbench"], licence="ODC-BY-1.0", card_licence="odc-by")
    monkeypatch.setitem(S.SOURCES, "ifbench", src)
    d = make_dataset(tmp_path)
    res = import_source("ifbench", d, 3, "0", TODAY, fx=FakeFetcher("ifbench", card="odc-by"))
    assert len(res.added) == 3 and all(i.startswith("ifbench-") for i in res.added)
    with pytest.raises(ImportRefused, match="licence"):
        import_source("ifbench", d, 3, "0", TODAY, fx=FakeFetcher("ifbench", card="mit"))


def test_ifeval_card_licence_change_is_refused(tmp_path):
    d = make_dataset(tmp_path)
    with pytest.raises(ImportRefused, match="apache-2.0"):
        run("ifeval", d, 3, fx=FakeFetcher("ifeval", card="cc-by-nc-4.0"))
    assert not (d / "ifeval.jsonl").exists()


def test_missing_extra_fails_with_the_setup_hint(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "core.third_party.ifbench.instructions_registry", None)
    d = make_dataset(tmp_path)
    snap = snapshot(d)
    with pytest.raises(ImportRefused, match=r"ifeval.*extra.*hop-top-eva\[ifeval\]"):
        run("ifeval", d, 3)
    assert snapshot(d) == snap
    r = CliRunner().invoke(dataset_app, ["import", "ifeval", "--into", str(d)])
    assert r.exit_code != 0


@needs_extra
def test_ifeval_order_is_seeded_and_independent_of_n():
    full = [c["id"] for c in stream("ifeval")]
    assert [c["id"] for c in itertools.islice(stream("ifeval"), 3)] == full[:3]
    assert [c["id"] for c in stream("ifeval")] == full
    assert [c["id"] for c in stream("ifeval", "other")] != full
    assert sorted(c["id"] for c in stream("ifeval", "other")) == sorted(full)


@needs_extra
def test_ifeval_larger_sample_appends_and_reimport_is_noop(tmp_path):
    d = make_dataset(tmp_path)
    first = run("ifeval", d, 2)
    assert len(first.added) == 2 and check(d).ok
    before = (d / "ifeval.jsonl").read_text().splitlines()
    second = run("ifeval", d, 4)
    after = (d / "ifeval.jsonl").read_text().splitlines()
    assert len(second.added) == 2 and len(second.skipped) == 2 and after[:2] == before
    snap = snapshot(d)
    again = import_source("ifeval", d, 4, "0", "2027-01-01", fx=FakeFetcher("ifeval"))
    assert again.added == [] and len(again.skipped) == 4 and not again.problems
    assert snapshot(d) == snap
