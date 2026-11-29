# tests/e2e/test_plugin_e2e.py
"""
E2E tests for Taylor's plugin authoring workflow (US-016 to US-020).

Verifies the plugin hook machinery in-process: no subprocess needed.
Covers custom evaluator registration, context propagation, and error isolation.
"""
import importlib
import sys
from pathlib import Path

import pytest

from core.models import Score
from core.plugins import EvaPlugin, EvaSpec, make_manager
from core.dataset import Dataset
from core.runner import Runner


# ---------------------------------------------------------------------------
# Minimal helpers
# ---------------------------------------------------------------------------

async def _echo_agent(prompt: str, target: str) -> str:
    """Fake agent: echoes the prompt unchanged."""
    return prompt


def _make_dataset(name: str = "plugin_test", target: str = "http://fake") -> Dataset:
    return Dataset.model_validate(
        {
            "name": name,
            "target": target,
            "evaluators": [{"name": "custom", "mode": "binary"}],
            "tests": [{"id": "p1", "input": "hello", "expected_output": "hello"}],
        }
    )


# ---------------------------------------------------------------------------
# US-016 + US-018: custom EvaPlugin subclass registers and fires run_eval
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_custom_plugin_run_hook_called():
    # US-016: As Taylor, I want to implement a custom evaluator by subclassing `EvaPlugin`
    # so that I can encode domain-specific quality rules without forking Eva.
    # US-018: As Taylor, I want to drop an eva_plugins.py file in the project root so that
    # local one-off evaluators are loaded without packaging overhead.
    """Custom EvaPlugin.run_eval hook is invoked by the Runner."""

    fired = []

    class AlwaysPassPlugin(EvaPlugin):
        @EvaSpec.hook_impl
        def run_eval(self, response: str, context: dict) -> Score:
            fired.append(response)
            return Score(value=1.0, reason="always pass")

    pm = make_manager()
    pm.register(AlwaysPassPlugin())
    runner = Runner(pm=pm, call_agent=_echo_agent, concurrency="sequential")
    run = await runner.execute(_make_dataset())

    assert len(fired) == 1
    assert fired[0] == "hello"
    assert run.passed


# ---------------------------------------------------------------------------
# US-019: context dict contains the full test case
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_plugin_receives_full_context():
    # US-019: As Taylor, I want the run_eval hook to receive the full response and context
    # dict so that my evaluator can make fine-grained decisions based on test metadata.
    """run_eval context contains test.id and test.input."""

    captured_contexts = []

    class ContextCapture(EvaPlugin):
        @EvaSpec.hook_impl
        def run_eval(self, response: str, context: dict) -> Score:
            captured_contexts.append(context)
            return Score(value=1.0)

    pm = make_manager()
    pm.register(ContextCapture())
    runner = Runner(pm=pm, call_agent=_echo_agent, concurrency="sequential")
    await runner.execute(_make_dataset())

    assert len(captured_contexts) == 1
    ctx = captured_contexts[0]
    assert "test" in ctx
    assert ctx["test"]["id"] == "p1"
    assert ctx["test"]["input"] == "hello"


# ---------------------------------------------------------------------------
# US-020: plugin error is isolated — run still completes
# ---------------------------------------------------------------------------

@pytest.mark.xfail(
    reason=(
        "US-020 gap: runner does not yet isolate plugin hook exceptions. "
        "pluggy propagates RuntimeError from run_eval back to the caller. "
        "Fix: wrap pm.hook.run_eval() in try/except in core/runner.py."
    ),
    strict=True,
)
@pytest.mark.asyncio
async def test_plugin_error_does_not_abort_run():
    # US-020: As Taylor, I want plugin errors to be isolated and reported as a failed score
    # rather than crashing the runner so that one bad plugin doesn't abort the whole suite.
    # CURRENT STATE: xfail — runner propagates plugin exceptions (gap documented above).
    """
    A plugin that raises must not propagate out of runner.execute.

    pluggy propagates hook-impl errors by default; the runner should catch and
    convert them to Score(value=0.0) rather than re-raising to the caller.
    This test is marked xfail to track the gap without blocking CI.
    """

    class BrokenPlugin(EvaPlugin):
        @EvaSpec.hook_impl
        def run_eval(self, response: str, context: dict) -> Score:
            raise RuntimeError("plugin internal failure")

    pm = make_manager()
    pm.register(BrokenPlugin())
    runner = Runner(pm=pm, call_agent=_echo_agent, concurrency="sequential")
    run = await runner.execute(_make_dataset())
    assert run is not None


# ---------------------------------------------------------------------------
# US-016: sample_plugin.py fixture loads correctly (local plugin file pattern)
# ---------------------------------------------------------------------------

def test_sample_plugin_fixture_loads():
    # US-016: As Taylor, I want to implement a custom evaluator by subclassing `EvaPlugin`
    # so that I can encode domain-specific quality rules without forking Eva.
    """Fixture sample_plugin.py is importable and registers correctly."""
    fixture_dir = str(Path("tests/fixtures/plugins"))
    sys.path.insert(0, fixture_dir)
    try:
        mod = importlib.import_module("sample_plugin")
        plugin_cls = mod.SamplePlugin
        pm = make_manager()
        pm.register(plugin_cls())
        hooks = pm.get_plugins()
        assert any(isinstance(p, plugin_cls) for p in hooks)
    finally:
        sys.path.pop(0)
        sys.modules.pop("sample_plugin", None)


# ---------------------------------------------------------------------------
# CLI --plugin with sibling import outside CWD (subprocess E2E)
# ---------------------------------------------------------------------------


def test_e2e_cli_run_with_plugin_outside_cwd_and_sibling_import(tmp_path):
    """`eva run --dataset ... --plugin <outside_cwd> --no-tui` loads a plugin importing a sibling module."""
    import json
    import os
    import subprocess

    from tests.fake_chat_server import FakeChatServer

    repo = Path(__file__).resolve().parents[2]
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    plugin_dir = tmp_path / "external_plugins"
    plugin_dir.mkdir()

    (plugin_dir / "sibling_scoring.py").write_text(
        "def verify_reply(text: str) -> tuple[float, str]:\n"
        "    if 'pong' in text:\n"
        "        return 1.0, 'sibling-helper-ok'\n"
        "    return 0.0, 'missing pong'\n"
    )
    plugin_file = plugin_dir / "my_plugins.py"
    plugin_file.write_text(
        "from core.models import Score\n"
        "from core.plugins import EvaPlugin, EvaSpec\n"
        "from sibling_scoring import verify_reply\n\n"
        "class PingPlugin(EvaPlugin):\n"
        "    @EvaSpec.hook_impl\n"
        "    def run_eval(self, response: str, context: dict) -> Score:\n"
        "        value, reason = verify_reply(response)\n"
        "        return Score(value=value, reason=reason, metadata={'evaluator_id': 'ping_check'})\n"
    )

    dataset_file = tmp_path / "suite.yaml"
    dataset_file.write_text(
        "name: ext_plugin_suite\n"
        "evaluators:\n"
        "  - name: ping_check\n"
        "    mode: binary\n"
        "tests:\n"
        "  - id: t1\n"
        "    input: ping\n"
    )

    env = {**os.environ, "PYTHONPATH": str(repo)}
    env.pop("EVA_JUDGE_MODEL", None)

    with FakeChatServer(lambda _prompt: {"content": "pong"}) as srv:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "cli.main",
                "run",
                "--dataset",
                str(dataset_file),
                "--provider",
                "openai",
                "--base-url",
                f"{srv.url}/v1",
                "--model",
                "fake-model",
                "--plugin",
                str(plugin_file),
                "--no-tui",
                "--format",
                "json",
            ],
            cwd=work_dir,
            env=env,
            capture_output=True,
            text=True,
        )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["passed"] is True
    assert len(data["results"]) == 1
    assert data["results"][0]["evaluator"] == "ping_check"
    assert data["results"][0]["score"]["reason"] == "sibling-helper-ok"


def test_e2e_cli_run_missing_plugin_exits_2(tmp_path):
    """`eva run --plugin <missing>` exits with code 2 before calling target."""
    import os
    import subprocess

    repo = Path(__file__).resolve().parents[2]
    dataset_file = tmp_path / "suite.yaml"
    dataset_file.write_text(
        "name: missing_plugin_suite\n"
        "target: http://127.0.0.1:9/chat\n"
        "evaluators:\n"
        "  - name: custom\n"
        "    mode: binary\n"
        "tests:\n"
        "  - id: t1\n"
        "    input: hello\n"
    )
    env = {**os.environ, "PYTHONPATH": str(repo)}
    env.pop("EVA_JUDGE_MODEL", None)

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "cli.main",
            "run",
            "--dataset",
            str(dataset_file),
            "--plugin",
            str(tmp_path / "does_not_exist.py"),
            "--no-tui",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2
    assert "not found" in (proc.stdout + proc.stderr).lower()


def test_e2e_cli_run_single_turn_url_json_envelope_with_plugin(tmp_path):
    """Single-turn HTTP URL target returning JSON {"output": ...} unwraps for --plugin evaluator."""
    import json
    import os
    import subprocess
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    repo = Path(__file__).resolve().parents[2]
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    plugin_file = tmp_path / "exact_plugin.py"
    plugin_file.write_text(
        "from core.models import Score\n"
        "from core.plugins import EvaPlugin, EvaSpec\n\n"
        "class ExactMatchPlugin(EvaPlugin):\n"
        "    @EvaSpec.hook_impl\n"
        "    def run_eval(self, response: str, context: dict) -> Score:\n"
        "        expected = context.get('expected_output')\n"
        "        ok = response == expected\n"
        "        return Score(\n"
        "            value=1.0 if ok else 0.0,\n"
        "            reason=None if ok else f'expected {expected!r}, got {response!r}',\n"
        "            metadata={'evaluator_id': 'exact_check'},\n"
        "        )\n"
    )

    dataset_file = tmp_path / "suite.yaml"
    dataset_file.write_text(
        "name: url_envelope_suite\n"
        "evaluators:\n"
        "  - name: exact_check\n"
        "    mode: binary\n"
        "tests:\n"
        "  - id: t1\n"
        "    input: hello\n"
        "    expected_output: hello\n"
    )

    class _EchoJSONHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            payload = json.dumps({"output": body["input"]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args) -> None:
            return

    srv = HTTPServer(("127.0.0.1", 0), _EchoJSONHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = srv.server_address
        env = {**os.environ, "PYTHONPATH": str(repo)}
        env.pop("EVA_JUDGE_MODEL", None)
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "cli.main",
                "run",
                "--dataset",
                str(dataset_file),
                "--target",
                f"http://{host}:{port}/echo",
                "--plugin",
                str(plugin_file),
                "--no-tui",
                "--format",
                "json",
            ],
            cwd=work_dir,
            env=env,
            capture_output=True,
            text=True,
        )
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["passed"] is True
    assert data["results"][0]["evaluator"] == "exact_check"
    assert data["results"][0]["score"]["value"] == 1.0
