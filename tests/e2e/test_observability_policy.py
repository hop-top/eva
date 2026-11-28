"""`eva run` stores artifacts under the eva.yaml observability policy."""
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fake_chat_server import FakeChatServer

pytestmark = pytest.mark.e2e

REPO = Path(__file__).resolve().parents[2]
SECRET = "sk-LIVEKEY1234567890"
PATTERN = "sk-[A-Za-z0-9]{8,}"


def eva(cwd, *args):
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    env.pop("EVA_JUDGE_MODEL", None)
    return subprocess.run(
        [sys.executable, "-m", "cli.main", *args],
        check=False, capture_output=True, text=True, cwd=cwd, env=env,
    )


def reply(prompt):
    return {
        "content": f"the key is {SECRET}",
        "reasoning_content": f"thinking about {SECRET}",
        "tool_calls": [
            {"name": "lookup", "arguments": {"token": SECRET}},
            {"name": "broken", "arguments": f"not json {SECRET}"},
        ],
    }


def setup(tmp_path, base, observability):
    (tmp_path / "eva.yaml").write_text(
        "observability:\n" + "".join(f"  {k}: {v}\n" for k, v in observability.items())
        if observability else ""
    )
    ds = tmp_path / "d.yaml"
    ds.write_text(
        "name: pol\n"
        f"target: {{provider: openai, base_url: '{base}/v1', model: m}}\n"
        "evaluators:\n  - {name: contains, substring: key}\n"
        "tests:\n"
        f"  - {{id: c1, input: 'my key is {SECRET}'}}\n"
    )
    return ds


def artifacts(tmp_path):
    con = sqlite3.connect(tmp_path / ".eva" / "state.db")
    rows = con.execute(
        "select kind, text_content, json_content, size_bytes, redacted "
        "from artifactrecord"
    ).fetchall()
    meta = con.execute("select metadata_json from toolcallrecord").fetchall()
    con.close()
    return rows, meta


def test_patterns_redact_every_artifact_kind_in_a_dataset_run(tmp_path):
    with FakeChatServer(reply) as srv:
        ds = setup(tmp_path, srv.url, {"redaction_patterns": json.dumps([PATTERN])})
        r = eva(tmp_path, "run", "--dataset", str(ds), "--no-tui")
    assert r.returncode in (0, 1), r.stdout + r.stderr
    rows, meta = artifacts(tmp_path)
    assert {k for k, *_ in rows} >= {"request", "response", "reasoning", "tool_args"}
    blob = json.dumps(rows) + json.dumps(meta)
    assert SECRET not in blob
    assert all(redacted for *_, redacted in rows)


def test_no_policy_keeps_content(tmp_path):
    with FakeChatServer(reply) as srv:
        ds = setup(tmp_path, srv.url, {})
        eva(tmp_path, "run", "--dataset", str(ds), "--no-tui")
    rows, _ = artifacts(tmp_path)
    assert SECRET in json.dumps(rows)


def test_size_cap_truncates_and_keeps_original_size(tmp_path):
    with FakeChatServer(reply) as srv:
        ds = setup(tmp_path, srv.url, {"artifact_max_size_bytes": 10})
        eva(tmp_path, "run", "--dataset", str(ds), "--no-tui")
    rows, _ = artifacts(tmp_path)
    by = {k: (t, j, s) for k, t, j, s, _ in rows}
    text, _, size = by["response"]
    assert len(text.encode()) == 10
    assert size == len(f"the key is {SECRET}".encode())
    for kind, t, j, s, _ in rows:
        assert len((t or j).encode()) <= 10, kind


@pytest.mark.parametrize(
    "setting",
    [
        {"redaction_patterns": json.dumps(["(unclosed"])},
        {"artifact_max_size_bytes": -1},
        {"retention_ttl_days": -3},
    ],
)
def test_bad_observability_config_exits_2_before_calling_the_target(tmp_path, setting):
    with FakeChatServer(reply) as srv:
        ds = setup(tmp_path, srv.url, setting)
        r = eva(tmp_path, "run", "--dataset", str(ds), "--no-tui")
        assert srv.requests == []
    assert r.returncode == 2, r.stdout + r.stderr
    out = r.stdout + r.stderr
    assert "observability" in out and "Traceback" not in out
