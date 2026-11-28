"""A refused `eva serve` start binds no port and leaves no process behind.

Every start-up refusal, in every serve mode (single process, `--workers`,
`--reload`), exits 2 with the whole process group gone. Servers run in their
own session so the group can be checked and reaped regardless of the outcome.
"""
from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from textwrap import dedent

import pytest

from tests.e2e.test_serve_judge import _env, _free_port, _project

pytestmark = pytest.mark.e2e

EXIT_BAD_INPUT = 2
MODES = [[], ["--workers", "2"], ["--reload"]]
MODE_IDS = ["single", "workers", "reload"]


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


def _port_bound(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


@pytest.fixture
def start(tmp_path):
    """Spawn `eva serve` in its own session; always reap the whole group."""
    groups: list[int] = []

    def _start(extra: list[str], *, no_auth: bool = True, env: dict | None = None,
               pythonpath: str | None = None):
        port = _free_port()
        e = _env(env)
        if pythonpath:
            e["PYTHONPATH"] = os.pathsep.join([pythonpath, e["PYTHONPATH"]])
        cmd = [sys.executable, "-m", "cli.main", "serve",
               "--host", "127.0.0.1", "--port", str(port),
               "--contracts-dir", str(tmp_path / "contracts"), *extra]
        if no_auth:
            cmd.insert(4, "--no-auth")
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            cwd=tmp_path, env=e, start_new_session=True,
        )
        groups.append(proc.pid)
        return proc, port

    yield _start
    for pgid in groups:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _assert_refused(proc, port, *, timeout=30):
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        pytest.fail("serve kept running after a refused start")
    err = proc.stderr.read()
    assert rc == EXIT_BAD_INPUT, err
    deadline = time.time() + 5
    while _group_alive(proc.pid) and time.time() < deadline:
        time.sleep(0.1)
    assert not _group_alive(proc.pid), "a child process survived the refused start"
    assert not _port_bound(port), "a port stayed bound after the refused start"
    return err


@pytest.mark.parametrize("mode", MODES, ids=MODE_IDS)
def test_bad_judge_config_leaves_nothing_running(tmp_path, start, mode):
    _project(tmp_path)
    (tmp_path / "eva.yaml").write_text(dedent("""
        judge:
          model: openai/judge-model
          base_url: http://127.0.0.1:1/v1
          api_key_env: UNSET_JUDGE_KEY
        """))
    proc, port = start(mode)
    err = _assert_refused(proc, port)
    assert "judge.api_key_env 'UNSET_JUDGE_KEY' is not set" in err
    assert "Traceback" not in err


@pytest.mark.parametrize("mode", MODES, ids=MODE_IDS)
def test_bad_observability_config_leaves_nothing_running(tmp_path, start, mode):
    _project(tmp_path)
    (tmp_path / "eva.yaml").write_text("observability:\n  redaction_patterns: ['(x']\n")
    proc, port = start(mode)
    err = _assert_refused(proc, port)
    assert "redaction_patterns" in err and "Traceback" not in err


@pytest.mark.parametrize("mode", MODES, ids=MODE_IDS)
def test_missing_key_store_leaves_nothing_running(tmp_path, start, mode):
    _project(tmp_path)
    proc, port = start(mode, no_auth=False)
    err = _assert_refused(proc, port)
    assert "EVA_REDIS_URL" in err and "Traceback" not in err


# A start that only a child process can refuse (the launcher's own check
# passed): the whole server must still come down, exit 2, and leave nothing.
_CHILD_ONLY = '''\
import os
# In a process spawned by the launcher (a grandchild of the test runner),
# the judge key the launcher saw is gone.
if os.getppid() != int(os.environ["TEST_RUNNER_PID"]):
    os.environ.pop("UNSET_JUDGE_KEY", None)
'''


@pytest.mark.parametrize("mode", MODES[1:], ids=MODE_IDS[1:])
def test_child_only_failure_stops_the_whole_server(tmp_path, start, mode):
    _project(tmp_path)
    (tmp_path / "eva.yaml").write_text(dedent("""
        judge:
          model: openai/judge-model
          base_url: http://127.0.0.1:1/v1
          api_key_env: UNSET_JUDGE_KEY
        """))
    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(_CHILD_ONLY)
    proc, port = start(
        mode,
        env={"UNSET_JUDGE_KEY": "k", "TEST_RUNNER_PID": str(os.getpid())},
        pythonpath=str(hook),
    )
    err = _assert_refused(proc, port, timeout=40)
    assert "judge.api_key_env 'UNSET_JUDGE_KEY' is not set" in err
