# tests/unit/test_loader.py
import json
import sys
from pathlib import Path

import pluggy
import pytest
from typer.testing import CliRunner

from cli.main import app
from core.loader import PluginLoadError, build_manager, load_file_plugin
from core.plugins import EvaSpec, make_manager

FIXTURES = Path("tests/fixtures/plugins")


def test_load_file_plugin():
    pm = pluggy.PluginManager("eva")
    pm.add_hookspecs(EvaSpec)
    load_file_plugin(pm, FIXTURES / "sample_plugin.py")
    results = pm.hook.run_eval(response="hello", context={})
    assert any(r.reason == "sample plugin" for r in results)


def test_load_missing_file_raises():
    pm = pluggy.PluginManager("eva")
    with pytest.raises(PluginLoadError):
        load_file_plugin(pm, Path("nonexistent.py"))


def test_build_manager_includes_builtins():
    pm = build_manager()
    # manager is created without errors
    assert pm is not None


def test_load_file_plugin_allows_sibling_imports(tmp_path, monkeypatch):
    plugin_dir = tmp_path / "ext_plugins"
    plugin_dir.mkdir()
    (plugin_dir / "eva_sibling_top_helper.py").write_text(
        "def make_reason(resp: str) -> str:\n    return f'top:{resp}'\n"
    )
    (plugin_dir / "eva_sibling_lazy_helper.py").write_text(
        "def make_suffix() -> str:\n    return ':lazy'\n"
    )
    plugin_file = plugin_dir / "my_plugin.py"
    plugin_file.write_text(
        "from core.models import Score\n"
        "from core.plugins import EvaPlugin, EvaSpec\n"
        "from eva_sibling_top_helper import make_reason\n\n"
        "class SiblingPlugin(EvaPlugin):\n"
        "    @EvaSpec.hook_impl\n"
        "    def run_eval(self, response: str, context: dict) -> Score:\n"
        "        from eva_sibling_lazy_helper import make_suffix\n"
        "        return Score(value=1.0, reason=make_reason(response) + make_suffix())\n"
    )

    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delitem(sys.modules, "eva_sibling_top_helper", raising=False)
    monkeypatch.delitem(sys.modules, "eva_sibling_lazy_helper", raising=False)

    pm = make_manager()
    load_file_plugin(pm, plugin_file)

    assert str(plugin_dir.resolve()) in sys.path
    results = pm.hook.run_eval(response="hello", context={})
    assert any(r.reason == "top:hello:lazy" for r in results)


def test_load_file_plugin_deduplicates_sys_path_and_avoids_module_collision(
    tmp_path, monkeypatch
):
    plugin_dir = tmp_path / "shared_dir"
    plugin_dir.mkdir()
    p1 = plugin_dir / "plugin_one.py"
    p2 = plugin_dir / "plugin_two.py"
    p1.write_text(
        "from core.models import Score\n"
        "from core.plugins import EvaPlugin, EvaSpec\n\n"
        "class OnePlugin(EvaPlugin):\n"
        "    @EvaSpec.hook_impl\n"
        "    def run_eval(self, response: str, context: dict) -> Score:\n"
        "        return Score(value=1.0, reason='one')\n"
    )
    p2.write_text(
        "from core.models import Score\n"
        "from core.plugins import EvaPlugin, EvaSpec\n\n"
        "class TwoPlugin(EvaPlugin):\n"
        "    @EvaSpec.hook_impl\n"
        "    def run_eval(self, response: str, context: dict) -> Score:\n"
        "        return Score(value=1.0, reason='two')\n"
    )

    monkeypatch.setattr(sys, "path", list(sys.path))
    pm = make_manager()
    load_file_plugin(pm, p1)
    load_file_plugin(pm, p2)

    resolved_dir = str(plugin_dir.resolve())
    assert sys.path.count(resolved_dir) == 1

    results = pm.hook.run_eval(response="hi", context={})
    reasons = {r.reason for r in results}
    assert {"one", "two"}.issubset(reasons)

    # Distinct module names stored in sys.modules
    matching_mods = [
        name for name in sys.modules if name.startswith("_eva_user_plugin_")
    ]
    assert len(set(matching_mods)) >= 2


def test_load_file_plugin_wraps_exec_error_in_plugin_load_error(tmp_path, monkeypatch):
    bad_plugin = tmp_path / "broken.py"
    bad_plugin.write_text("import nonexistent_module_for_eva_test_xyz\n")

    monkeypatch.setattr(sys, "path", list(sys.path))
    pm = make_manager()
    with pytest.raises(PluginLoadError):
        load_file_plugin(pm, bad_plugin)


def test_build_manager_with_plugin_files_and_backwards_compat(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "path", list(sys.path))

    # Optional plugin_file that does not exist still succeeds
    pm_optional = build_manager(plugin_file=tmp_path / "missing_default.py")
    assert pm_optional is not None

    # Explicit plugin_files with missing file raises PluginLoadError
    with pytest.raises(PluginLoadError):
        build_manager(plugin_files=[tmp_path / "does_not_exist.py"])

    # Explicit plugin_files loads all specified files
    p1 = tmp_path / "a.py"
    p2 = tmp_path / "b.py"
    p1.write_text(
        "from core.models import Score\n"
        "from core.plugins import EvaPlugin, EvaSpec\n\n"
        "class PluginA(EvaPlugin):\n"
        "    @EvaSpec.hook_impl\n"
        "    def run_eval(self, response: str, context: dict) -> Score:\n"
        "        return Score(value=1.0, reason='from_a')\n"
    )
    p2.write_text(
        "from core.models import Score\n"
        "from core.plugins import EvaPlugin, EvaSpec\n\n"
        "class PluginB(EvaPlugin):\n"
        "    @EvaSpec.hook_impl\n"
        "    def run_eval(self, response: str, context: dict) -> Score:\n"
        "        return Score(value=1.0, reason='from_b')\n"
    )
    pm = build_manager(plugin_files=[p1, p2])
    reasons = {r.reason for r in pm.hook.run_eval(response="x", context={})}
    assert {"from_a", "from_b"}.issubset(reasons)


def test_cli_run_missing_plugin_exits_2(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ds = tmp_path / "suite.yaml"
    ds.write_text(
        "name: s\n"
        "target: http://127.0.0.1:9/chat\n"
        "evaluators:\n"
        "  - name: custom_check\n"
        "    mode: binary\n"
        "tests:\n"
        "  - id: t1\n"
        "    input: hi\n"
    )
    runner = CliRunner()
    res = runner.invoke(
        app,
        ["run", "--dataset", str(ds), "--plugin", str(tmp_path / "nope.py"), "--no-tui"],
    )
    assert res.exit_code == 2
    assert "plugin file not found" in res.output.lower()


def test_cli_run_plugin_rejected_in_contract_mode(tmp_path):
    contract = tmp_path / "c.yaml"
    contract.write_text(
        "name: c\nprovider: openai\nevaluators:\n  - name: contains\n    substring: ok\n"
    )
    inp = tmp_path / "in.txt"
    inp.write_text("ok")
    plugin = tmp_path / "p.py"
    plugin.write_text("")

    runner = CliRunner()
    res = runner.invoke(
        app,
        ["run", "--contract", str(contract), "--input", str(inp), "--plugin", str(plugin)],
    )
    assert res.exit_code == 2
    assert "--plugin" in res.output
    assert "dataset mode" in res.output.lower()


def test_cli_run_with_valid_plugin_loads_custom_evaluator(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    plugin_dir = tmp_path / "ext"
    plugin_dir.mkdir()
    (plugin_dir / "cli_sibling_helper.py").write_text(
        "def score_text(text: str) -> str:\n    return f'checked:{text}'\n"
    )
    plugin_file = plugin_dir / "custom_eval.py"
    plugin_file.write_text(
        "from core.models import Score\n"
        "from core.plugins import EvaPlugin, EvaSpec\n"
        "from cli_sibling_helper import score_text\n\n"
        "class CustomCheck(EvaPlugin):\n"
        "    @EvaSpec.hook_impl\n"
        "    def run_eval(self, response: str, context: dict) -> Score:\n"
        "        return Score(\n"
        "            value=1.0,\n"
        "            reason=score_text(response),\n"
        "            metadata={'evaluator_id': 'custom_check'},\n"
        "        )\n"
    )
    ds = tmp_path / "suite.yaml"
    ds.write_text(
        "name: plugin_cli_test\n"
        "target: http://fake.local/chat\n"
        "evaluators:\n"
        "  - name: custom_check\n"
        "    mode: binary\n"
        "tests:\n"
        "  - id: t1\n"
        "    input: hello\n"
    )

    async def _fake_agent(prompt: str, target_url: str, **_kwargs) -> str:
        return "agent-reply"

    monkeypatch.chdir(work_dir)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delitem(sys.modules, "cli_sibling_helper", raising=False)
    monkeypatch.setattr("cli.main._build_call_agent", lambda _ds, **_kwargs: _fake_agent)

    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "run",
            "--dataset",
            str(ds),
            "--plugin",
            str(plugin_file),
            "--no-tui",
            "--format",
            "json",
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["passed"] is True
    assert len(payload["results"]) == 1
    assert payload["results"][0]["evaluator"] == "custom_check"
    assert payload["results"][0]["score"]["reason"] == "checked:agent-reply"


def test_cli_run_repeatable_plugin_flags(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    p1 = tmp_path / "p1.py"
    p2 = tmp_path / "p2.py"
    p1.write_text(
        "from core.models import Score\n"
        "from core.plugins import EvaPlugin, EvaSpec\n\n"
        "class CheckOne(EvaPlugin):\n"
        "    @EvaSpec.hook_impl\n"
        "    def run_eval(self, response: str, context: dict) -> Score:\n"
        "        return Score(value=1.0, reason='r1', metadata={'evaluator_id': 'c1'})\n"
    )
    p2.write_text(
        "from core.models import Score\n"
        "from core.plugins import EvaPlugin, EvaSpec\n\n"
        "class CheckTwo(EvaPlugin):\n"
        "    @EvaSpec.hook_impl\n"
        "    def run_eval(self, response: str, context: dict) -> Score:\n"
        "        return Score(value=1.0, reason='r2', metadata={'evaluator_id': 'c2'})\n"
    )
    ds = tmp_path / "suite.yaml"
    ds.write_text(
        "name: multi_plugin\n"
        "target: http://fake.local/chat\n"
        "evaluators:\n"
        "  - name: c1\n"
        "    mode: binary\n"
        "  - name: c2\n"
        "    mode: binary\n"
        "tests:\n"
        "  - id: t1\n"
        "    input: hi\n"
    )

    async def _fake_agent(prompt: str, target_url: str, **_kwargs) -> str:
        return "ok"

    monkeypatch.chdir(work_dir)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr("cli.main._build_call_agent", lambda _ds, **_kwargs: _fake_agent)

    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "run",
            "--dataset",
            str(ds),
            "--plugin",
            str(p1),
            "--plugin",
            str(p2),
            "--no-tui",
            "--format",
            "json",
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["passed"] is True
    assert {r["evaluator"] for r in payload["results"]} == {"c1", "c2"}
