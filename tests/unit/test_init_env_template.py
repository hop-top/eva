"""`eva init` writes only variables that eva reads."""
from typer.testing import CliRunner

from cli.main import app


def test_init_env_file_has_no_storage_variable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["init"])
    assert result.exit_code == 0, result.output
    env = (tmp_path / ".env").read_text()
    assert "EVA_STORAGE" not in env
    assert "EVA_JUDGE_MODEL" in env
