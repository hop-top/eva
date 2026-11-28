"""`eva init` and `.env.example` name only variables that eva reads."""
import re
from pathlib import Path

from typer.testing import CliRunner

from cli.main import ENV_TEMPLATE, app

ROOT = Path(__file__).resolve().parents[2]
CODE_DIRS = ("core", "cli", "server", "plugins")
_NAME = re.compile(r"^\s*#?\s*([A-Z][A-Z0-9_]+)=", re.M)


def _reads(name: str) -> bool:
    """True when a non-test Python source mentions the variable name."""
    for d in CODE_DIRS:
        for path in (ROOT / d).rglob("*.py"):
            if "tests" in path.parts:
                continue
            text = path.read_text(errors="ignore")
            if name in text.replace(ENV_TEMPLATE, ""):
                return True
    return False


def test_init_env_file_has_no_storage_variable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["init"])
    assert result.exit_code == 0, result.output
    env = (tmp_path / ".env").read_text()
    assert "EVA_STORAGE" not in env
    assert "EVA_JUDGE_MODEL" in env


def test_every_templated_env_name_is_read_by_code():
    names = set(_NAME.findall(ENV_TEMPLATE))
    names |= set(_NAME.findall((ROOT / ".env.example").read_text()))
    names = {n for n in names if n.startswith("EVA_")}
    assert names, "expected EVA_* names in the templates"
    unread = sorted(n for n in names if not _reads(n))
    assert not unread, f"templated but never read: {unread}"
