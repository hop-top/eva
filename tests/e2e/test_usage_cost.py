"""Cost estimates stored by `eva run` and shown by `eva usage report`."""
import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from sqlmodel import Session, select

from core.storage import SqliteStorage, UsageRecordRecord
from tests.fake_chat_server import FakeChatServer

pytestmark = pytest.mark.e2e

REPO = Path(__file__).resolve().parents[2]
USAGE = {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500}
# gpt-4o: 1000 * 0.0025/1k + 500 * 0.0100/1k
GPT4O_COST = 0.0075


def eva(cwd, *args):
    env = {**os.environ, "PYTHONPATH": str(REPO), "COLUMNS": "200", "NO_COLOR": "1"}
    env.pop("EVA_JUDGE_MODEL", None)
    return subprocess.run(
        [sys.executable, "-m", "cli.main", *args],
        check=False, capture_output=True, text=True, cwd=cwd, env=env,
    )


def _dataset(tmp_path, provider="openai", model="gpt-4o"):
    ds = tmp_path / "ds.yaml"
    ds.write_text(
        "name: costds\n"
        f"target: {{provider: {provider}, model: {model}}}\n"
        "evaluators:\n  - {name: final_answer, mode: binary}\n"
        "tests:\n  - {id: a, input: 'say 6', expected_output: '6'}\n"
    )
    return ds


def _usage_rows(cwd):
    storage = SqliteStorage(db_url=f"sqlite:///{cwd}/.eva/state.db")
    with Session(storage.engine) as s:
        return s.exec(select(UsageRecordRecord)).all()


def _run_chat(tmp_path, model, reply_model=None):
    reply = {"content": "Final answer: 6", "usage": USAGE}
    if reply_model:
        reply["model"] = reply_model
    with FakeChatServer(lambda p: reply) as srv:
        r = eva(tmp_path, "run", "--dataset", str(_dataset(tmp_path, model=model)),
                "--no-tui", "--base-url", f"{srv.url}/v1")
    assert r.returncode == 0, r.stdout + r.stderr


def test_chat_run_stores_cost_for_priced_model(tmp_path):
    _run_chat(tmp_path, "gpt-4o")
    (row,) = _usage_rows(tmp_path)
    assert row.prompt_tokens == 1000
    assert row.estimated_cost_usd == pytest.approx(GPT4O_COST)
    rep = eva(tmp_path, "usage", "report")
    assert "Est. cost (USD):   $    0.007500" in rep.stdout
    assert "unknown" not in rep.stdout


def test_chat_run_unknown_model_cost_null_and_reported_unknown(tmp_path):
    _run_chat(tmp_path, "my-local-model")
    (row,) = _usage_rows(tmp_path)
    assert row.estimated_cost_usd is None
    rep = eva(tmp_path, "usage", "report")
    assert rep.returncode == 0, rep.stderr
    assert "$0.000000" not in rep.stdout and "$    0.000000" not in rep.stdout
    assert re.search(r"Est\. cost \(USD\):\s+unknown", rep.stdout)
    assert re.search(r"my-local-model.*unknown", rep.stdout)


def test_report_mixed_priced_and_unpriced(tmp_path):
    _run_chat(tmp_path, "gpt-4o")
    _run_chat(tmp_path, "my-local-model")
    rep = eva(tmp_path, "usage", "report")
    assert "0.007500" in rep.stdout
    assert "1 unpriced" in rep.stdout


class _UrlAgent(BaseHTTPRequestHandler):
    reply: bytes = b""

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        self.rfile.read(n)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(self.reply)

    def log_message(self, *args):
        pass


def _run_url(tmp_path, reply: dict):
    handler = type("H", (_UrlAgent,), {"reply": json.dumps(reply).encode()})
    server = HTTPServer(("127.0.0.1", 0), handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        ds = tmp_path / "url.yaml"
        ds.write_text(
            "name: urlds\n"
            "evaluators:\n  - {name: contains, mode: binary, substring: '6'}\n"
            "tests:\n  - {id: a, input: 'say 6'}\n"
        )
        r = eva(tmp_path, "run", "--dataset", str(ds), "--no-tui",
                "--target", f"http://127.0.0.1:{server.server_port}/x")
    finally:
        server.shutdown()
        server.server_close()
    assert r.returncode in (0, 1), r.stdout + r.stderr


@pytest.mark.parametrize("model", ["gpt-4o", "openai/gpt-4o"])
def test_url_target_usage_stored_with_cost(tmp_path, model):
    _run_url(tmp_path, {"answer": "6", "model": model, "usage": USAGE})
    (row,) = _usage_rows(tmp_path)
    assert row.total_tokens == 1500
    assert row.provider == "openai"
    assert row.estimated_cost_usd == pytest.approx(GPT4O_COST)


def test_url_target_without_usage_stores_no_row(tmp_path):
    _run_url(tmp_path, {"answer": "6"})
    assert _usage_rows(tmp_path) == []
