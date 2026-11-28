"""`eva serve` applies eva.yaml's observability policy to recorded traffic."""
from __future__ import annotations

import subprocess
import sys

import httpx
import pytest

from tests.e2e.test_serve_storage import (
    _Agent, _env, _free_port, _project, _query, _spawn, _stop, _wait_healthy,
)

pytestmark = pytest.mark.e2e


def _eva(proj, *args, timeout):
    return subprocess.run(
        [sys.executable, "-m", "cli.main", *args],
        capture_output=True, text=True, cwd=proj, env=_env(proj / "home"),
        timeout=timeout,
    )


def _serve_with_policy(tmp_path, policy: str, *extra):
    with _Agent() as agent:
        proj = _project(tmp_path, agent.url)
        (proj / "eva.yaml").write_text(policy)
        port = _free_port()
        proc = _spawn(proj, port, *extra)
        try:
            _wait_healthy(proc, port)
            r = httpx.post(f"http://127.0.0.1:{port}/v1/proxy", json={
                "target": agent.url, "body": {"q": "hi"}, "evaluators": []}, timeout=15)
            assert r.status_code == 200
        finally:
            _stop(proc)
    return proj


@pytest.mark.parametrize("extra", [(), ("--workers", "2")])
def test_serve_redacts_and_truncates_recorded_artifacts(tmp_path, extra):
    proj = _serve_with_policy(
        tmp_path,
        "observability:\n  redaction_patterns: ['hel+o']\n  artifact_max_size_bytes: 9\n",
        *extra,
    )
    rows = _query(
        proj / ".eva" / "state.db",
        "select kind, text_content, json_content, size_bytes, redacted "
        "from artifactrecord",
    )
    by = {r[0]: r for r in rows if r[0] != "contract"}
    assert set(by) == {"request", "response"}
    # the project's two contracts are versioned once each at start-up, whatever the worker count
    assert len([r for r in rows if r[0] == "contract"]) == 2
    assert "hello" not in repr(rows)
    assert by["response"][4] == 1
    assert len((by["response"][1]).encode()) <= 9 and by["response"][3] > 9


def test_serve_with_invalid_observability_config_exits_2(tmp_path):
    (tmp_path / "home").mkdir()
    (tmp_path / "eva.yaml").write_text("observability:\n  redaction_patterns: ['(x']\n")
    try:
        r = _eva(tmp_path, "serve", "--no-auth", "--port", str(_free_port()), timeout=60)
    except subprocess.TimeoutExpired:
        pytest.fail("serve started instead of rejecting the config")
    assert r.returncode == 2, r.stderr
    assert "redaction_patterns" in r.stderr and "Traceback" not in r.stderr
