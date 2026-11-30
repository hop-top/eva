"""`eva run` with a preflight gate: output, exit code, dry-run, resume."""
import json
import os
import subprocess
import sys
from pathlib import Path

from tests.fake_chat_server import FakeChatServer

REPO = Path(__file__).resolve().parents[2]
BASE_KEYS = {
    "run_id", "dataset", "target", "results", "started_at", "duration_ms",
    "passed", "skipped", "cases", "categories", "since", "repeat", "k",
    "pass_at_1", "pass_at_k", "pass_pow_k",
}


def eva(cwd, *args):
    env = {
        **os.environ, "PYTHONPATH": str(REPO), "HOME": str(cwd),
        "XDG_CONFIG_HOME": str(cwd / "cfg"), "XDG_DATA_HOME": str(cwd / "data"),
        "XDG_CACHE_HOME": str(cwd / "cache"),
    }
    env.pop("APS_DATA_PATH", None)
    return subprocess.run(
        [sys.executable, "-m", "cli.main", *args],
        check=False, capture_output=True, text=True, cwd=cwd, env=env,
    )


def reply(prompt):
    return {"content": "nope" if "BAD" in prompt else "ok"}


def write_ds(tmp_path, url, cases, preflight):
    lines = [
        "name: gate",
        f"target: {{provider: openai, model: m1, api_key_env: null, base_url: {url}/v1}}",
        "evaluators: [{name: contains, substring: ok}]",
    ]
    if preflight is not None:
        lines.append("preflight: " + json.dumps(preflight))
    lines.append("tests:")
    for cid, cat in cases:
        bad = " BAD" if cid.endswith("x") else ""
        lines.append(
            f'  - {{id: {cid}, input: "{cid}{bad}", metadata: {{category: {cat}}}}}')
    p = tmp_path / "gate.yaml"
    p.write_text("\n".join(lines) + "\n")
    return p


CASES = [("a1x", "a"), ("a2x", "a"), ("b1", "b"), ("a3", "a"), ("b2", "b")]


def test_stopped_run_json_text_and_exit(tmp_path):
    with FakeChatServer(reply) as srv:
        ds = write_ds(tmp_path, srv.url, [("a1x", "a"), ("a2x", "a"), ("a3", "a"),
                                          ("b1", "b")], {"per_category": 2})
        j = eva(tmp_path, "run", "--dataset", str(ds), "--format", "json")
        t = eva(tmp_path, "run", "--dataset", str(ds), "--no-tui")
    assert j.returncode == 4, j.stderr
    out = json.loads(j.stdout)
    assert out["stopped_early"] is True
    assert out["stop_reason"] == "preflight_ratio"
    assert out["not_run"] == 1 and out["skipped_categories"] == []
    assert out["not_run_by_category"] == {"a": 1}
    assert out["preflight"]["per_category"] == {
        "a": {"passed": 0, "total": 2}, "b": {"passed": 1, "total": 1}}
    assert out["passed"] is False
    assert t.returncode == 4
    assert "RUN STOPPED EARLY (preflight_ratio)" in t.stdout
    assert "Not a complete score" in t.stdout
    assert "a: 0/2" in t.stdout
    assert "(partial: run stopped early)" in t.stdout


def test_skipped_category_json_and_text(tmp_path):
    cases = [("a1", "a"), ("a2", "a"), ("b1x", "b"), ("b2x", "b"), ("b3", "b"),
             ("a3", "a")]
    with FakeChatServer(reply) as srv:
        ds = write_ds(tmp_path, srv.url, cases, {"per_category": 2})
        j = eva(tmp_path, "run", "--dataset", str(ds), "--format", "json")
        t = eva(tmp_path, "run", "--dataset", str(ds), "--no-tui")
    out = json.loads(j.stdout)
    assert out["stopped_early"] is False
    assert out["skipped_categories"] == ["b"]
    assert out["not_run"] == 1 and out["not_run_by_category"] == {"b": 1}
    assert j.returncode == 1  # completed, failing cases: existing convention
    assert "Categories skipped after preflight: b" in t.stdout
    assert "By category (cases that ran only):" in t.stdout


def test_no_gate_json_keys_unchanged(tmp_path):
    with FakeChatServer(reply) as srv:
        ds = write_ds(tmp_path, srv.url, CASES, None)
        j = eva(tmp_path, "run", "--dataset", str(ds), "--format", "json")
    assert set(json.loads(j.stdout)) == BASE_KEYS


def test_no_preflight_flag_runs_everything(tmp_path):
    with FakeChatServer(reply) as srv:
        ds = write_ds(tmp_path, srv.url, CASES, {"per_category": 2})
        j = eva(tmp_path, "run", "--dataset", str(ds), "--format", "json",
                "--no-preflight")
        assert len(srv.requests) == 5
    out = json.loads(j.stdout)
    assert set(out) == BASE_KEYS and j.returncode == 1


def test_dry_run_lists_preflight_set(tmp_path):
    with FakeChatServer(reply) as srv:
        ds = write_ds(tmp_path, srv.url, CASES, {"per_category": 1})
        t = eva(tmp_path, "run", "--dataset", str(ds), "--dry-run")
        j = eva(tmp_path, "run", "--dataset", str(ds), "--dry-run",
                "--format", "json")
        n = eva(tmp_path, "run", "--dataset", str(ds), "--dry-run",
                "--no-preflight", "--format", "json")
        assert srv.requests == []
    assert "Preflight set (runs first):" in t.stdout
    assert "a: a1x" in t.stdout and "b: b1" in t.stdout
    assert json.loads(j.stdout)["preflight"] == {"a": ["a1x"], "b": ["b1"]}
    assert "preflight" not in json.loads(n.stdout)


def test_missing_resumes_after_a_stop(tmp_path):
    with FakeChatServer(reply) as srv:
        ds = write_ds(tmp_path, srv.url, [("a1x", "a"), ("a2", "a"), ("a3", "a")],
                      {"per_category": 1})
        first = eva(tmp_path, "run", "--dataset", str(ds), "--format", "json")
        assert first.returncode == 4
        n_first = len(srv.requests)
        d = eva(tmp_path, "run", "--dataset", str(ds), "--missing", "--dry-run",
                "--format", "json")
    assert n_first == 1
    assert json.loads(d.stdout)["selected"] == ["a2", "a3"]


def test_bad_block_exits_2(tmp_path):
    with FakeChatServer(reply) as srv:
        ds = write_ds(tmp_path, srv.url, CASES, {"min_pass_ratio": 3})
        r = eva(tmp_path, "run", "--dataset", str(ds), "--no-tui")
        assert srv.requests == []
    assert r.returncode == 2 and "min_pass_ratio" in r.stdout + r.stderr


def test_no_preflight_with_contract_exits_2(tmp_path):
    r = eva(tmp_path, "run", "--contract", "c.yaml", "--input", "x",
            "--no-preflight")
    assert r.returncode == 2


def test_runs_show_reports_the_stop(tmp_path):
    with FakeChatServer(reply) as srv:
        ds = write_ds(tmp_path, srv.url, [("a1x", "a"), ("a2", "a")],
                      {"per_category": 1})
        out = json.loads(eva(tmp_path, "run", "--dataset", str(ds),
                             "--format", "json").stdout)
    rid = out["run_id"]
    lst = json.loads(eva(tmp_path, "runs", "list", "--format", "json").stdout)
    row = lst["runs"][0]
    assert row["stopped_early"] is True and row["stop_reason"] == "preflight_ratio"
    t = eva(tmp_path, "runs", "show", "--run-id", rid)
    assert "Stopped early (preflight_ratio)" in t.stdout
