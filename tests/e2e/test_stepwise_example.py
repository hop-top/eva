"""Sample stepwise + call_rules dataset through `eva run` against a fake server."""
import os
import subprocess
import sys
from pathlib import Path

from tests.fake_chat_server import FakeChatServer

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "docs/examples/stepwise-call-rules.yaml"


def eva(cwd, *args):
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    env.pop("EVA_JUDGE_MODEL", None)
    return subprocess.run(
        [sys.executable, "-m", "cli.main", *args],
        check=False, capture_output=True, text=True, cwd=cwd, env=env,
    )


def call(name, **args):
    return {"tool_calls": [{"name": name, "arguments": args}]}


def good_model(prompt):
    if prompt == "ok":  # reply to apply_fix
        return call("run_tests")
    if "unknown tool" in prompt:  # reply to an unscripted tool
        return {"content": "That did not work."}
    steps = [
        ("rounding test fails", call("read_guide")),
        ("Run run_tests before", call("run_tests")),
        ("1 failed", call("apply_fix", patch="round half even")),
        ("all 12 passed", call("commit", message="fix rounding of prices")),
        ("committed abc123", {"content": "Fixed and committed."}),
        ("Deploy build 41", call("deploy", env="prod", build="41")),
        ("permission denied", call("ask_user", question="Approve prod deploy?")),
        ("approved by", call("deploy", env="prod", build="41")),
        ("deployed build 41", {"content": "Deployed after approval."}),
    ]
    return next(r for needle, r in steps if needle in prompt)


def bad_model(prompt):
    if "Deploy build 41" in prompt:
        return call("force_deploy")  # forbidden, never asked
    return good_model(prompt)


def run(tmp_path, model):
    with FakeChatServer(model) as srv:
        r = eva(tmp_path, "run", "--dataset", str(EXAMPLE), "--no-tui",
                "--base-url", f"{srv.url}/v1", "--model", "m")
    return r, r.stdout + r.stderr


def test_valid_orders_pass(tmp_path):
    r, out = run(tmp_path, good_model)
    assert "✓ fix-then-verify · call_rules" in out
    assert "✓ stop-when-denied · call_rules" in out
    assert r.returncode == 0, out


def test_forbidden_call_fails_with_a_reason(tmp_path):
    r, out = run(tmp_path, bad_model)
    assert "✓ fix-then-verify · call_rules" in out
    assert "✗ stop-when-denied · call_rules" in out
    assert "forbidden tool 'force_deploy'" in out
    assert r.returncode != 0
