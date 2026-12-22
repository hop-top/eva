"""`eva run` on a dataset that names a tool hook, with and without the operator's opt-in."""
import os
import subprocess
import sys
from pathlib import Path

import yaml

from tests.fake_chat_server import FakeChatServer

REPO = Path(__file__).resolve().parents[2]
TOOLS = [{"type": "function", "function": {"name": "ship", "parameters": {"type": "object"}}}]


def eva_run(cwd, base_url, **env):
    (cwd / "ds.yaml").write_text(yaml.safe_dump({
        "name": "hooked", "evaluators": [{"name": "call_rules"}],
        "target": {"provider": "openai", "model": "m", "base_url": f"{base_url}/v1",
                   "tool_hook": [sys.executable, "-c", "pass"]},
        "tests": [{"id": "c1", "input": "ship it", "tools": TOOLS,
                   "tool_replies": {"default": {"content": "ok"}},
                   "metadata": {"call_rules": {"required": ["ship"]}}}]}))
    base = {k: v for k, v in os.environ.items() if k not in ("EVA_ALLOW_TOOL_HOOKS", "EVA_JUDGE_MODEL")}
    return subprocess.run(
        [sys.executable, "-m", "cli.main", "run", "--dataset", "ds.yaml"], check=False,
        capture_output=True, text=True, cwd=cwd, env={**base, "PYTHONPATH": str(REPO), **env})


def test_without_opt_in_is_a_configuration_error(tmp_path):
    p = eva_run(tmp_path, "http://127.0.0.1:9")
    assert p.returncode == 2, p.stdout + p.stderr
    assert "Error:" in p.stdout and "EVA_ALLOW_TOOL_HOOKS=1" in p.stdout.replace("\n", "")
    assert "Traceback" not in p.stdout + p.stderr


def test_with_opt_in_it_runs(tmp_path):
    script = [{"tool_calls": [{"name": "ship", "arguments": {}}]}, {"content": "done"}]
    with FakeChatServer(script=script) as srv:
        p = eva_run(tmp_path, srv.url, EVA_ALLOW_TOOL_HOOKS="1")
    assert p.returncode == 0, p.stdout + p.stderr
