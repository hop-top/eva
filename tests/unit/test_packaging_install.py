"""Packaging and git+https install tests without private submodule access."""

from __future__ import annotations

import os
import shutil
import subprocess
import tomllib
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DUMMY_COMMIT_SHA = "2f73b796ac7521482bd4fbaf277288a50346dea6"


def _isolated_git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "GIT_SSH_COMMAND": "false",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
    )
    if extra:
        env.update(extra)
    return env


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_isolated_git_env(),
        capture_output=True,
        text=True,
        check=check,
    )


def _parse_gitmodules(path: Path) -> dict[str, dict[str, str]]:
    if not path.exists():
        return {}
    proc = subprocess.run(
        ["git", "config", "--file", str(path), "--list"],
        env=_isolated_git_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    submodules: dict[str, dict[str, str]] = {}
    for line in proc.stdout.splitlines():
        if not line.startswith("submodule.") or "=" not in line:
            continue
        key_part, value = line.split("=", 1)
        # Format: submodule.<name>.<field>
        _, rest = key_part.split(".", 1)
        name, field = rest.rsplit(".", 1)
        submodules.setdefault(name, {})[field] = value
    return submodules


def _init_repo_with_gitmodules(dest: Path, *, include_sources: bool = False) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    gitmodules = ROOT / ".gitmodules"
    submodules = _parse_gitmodules(gitmodules)

    if gitmodules.exists():
        shutil.copy2(gitmodules, dest / ".gitmodules")

    if include_sources:
        shutil.copy2(ROOT / "pyproject.toml", dest / "pyproject.toml")
        shutil.copy2(ROOT / "README.md", dest / "README.md")
        for pkg in ("core", "cli", "server"):
            shutil.copytree(
                ROOT / pkg,
                dest / pkg,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
    else:
        (dest / "README.md").write_text("placeholder\n")

    _git(dest, "init", "-b", "main")
    _git(dest, "add", ".")
    for cfg in submodules.values():
        sub_path = cfg.get("path")
        if sub_path:
            _git(
                dest,
                "update-index",
                "--add",
                "--cacheinfo",
                f"160000,{DUMMY_COMMIT_SHA},{sub_path}",
            )
    _git(
        dest,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        "initial",
    )
    return dest


def test_private_submodules_opt_out_of_default_update() -> None:
    submodules = _parse_gitmodules(ROOT / ".gitmodules")
    for name, cfg in submodules.items():
        url = cfg.get("url", "")
        if url.startswith(("git@", "ssh://")):
            assert cfg.get("update") == "none", (
                f"submodule {name!r} uses SSH URL {url!r} without `update = none`"
            )


def test_gitmodules_submodule_update_succeeds_without_ssh(tmp_path: Path) -> None:
    origin = _init_repo_with_gitmodules(tmp_path / "origin")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", str(origin), str(clone))

    result = _git(clone, "submodule", "update", "--init", "--recursive", check=False)
    assert result.returncode == 0, (
        f"git submodule update failed without SSH access:\n{result.stderr}"
    )


def test_uv_git_install_succeeds_without_private_submodule_access(
    tmp_path: Path,
) -> None:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not available on PATH")

    origin = _init_repo_with_gitmodules(tmp_path / "origin", include_sources=True)
    venv = tmp_path / "venv"
    subprocess.run([uv, "venv", str(venv)], check=True, capture_output=True, text=True)

    python_bin = venv / "bin" / "python"
    result = subprocess.run(
        [
            uv,
            "pip",
            "install",
            "--python",
            str(python_bin),
            "--no-deps",
            f"git+file://{origin}",
        ],
        env=_isolated_git_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"uv pip install from git failed without private submodule access:\n"
        f"{result.stdout}\n{result.stderr}"
    )

    check_dist = subprocess.run(
        [
            str(python_bin),
            "-c",
            "import importlib.metadata as md; print(md.version('hop-top-eva'))",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert check_dist.returncode == 0, check_dist.stderr
    assert check_dist.stdout.strip()


def test_wheel_build_config_valid_without_ee(tmp_path: Path) -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert pyproject["build-system"]["build-backend"] == "hatchling.build"

    packages = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"]
    for pkg in ("core", "cli", "server"):
        assert pkg in packages
        assert (ROOT / pkg).is_dir()

    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not available on PATH")

    src = tmp_path / "src"
    src.mkdir()
    shutil.copy2(ROOT / "pyproject.toml", src / "pyproject.toml")
    shutil.copy2(ROOT / "README.md", src / "README.md")
    for pkg in ("core", "cli", "server"):
        shutil.copytree(
            ROOT / pkg,
            src / pkg,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    assert not (src / "ee").exists()

    dist = tmp_path / "dist"
    result = subprocess.run(
        [uv, "build", "--wheel", "--out-dir", str(dist)],
        cwd=src,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"uv build --wheel failed:\n{result.stderr}"

    wheels = list(dist.glob("*.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0]) as zf:
        top_dirs = {name.split("/", 1)[0] for name in zf.namelist()}
    assert {"core", "cli", "server"}.issubset(top_dirs)
    assert "ee" not in top_dirs


def test_contributing_documents_ee_submodule_opt_in() -> None:
    submodules = _parse_gitmodules(ROOT / ".gitmodules")
    if "ee" not in submodules:
        return
    contributing = (ROOT / "CONTRIBUTING.md").read_text()
    assert "git submodule update --init --checkout ee" in contributing
