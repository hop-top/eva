"""`eva invocations show` lists the contract version and the retrieval artifact."""
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from core.contract import contract_hash
from core.models import Artifact, Invocation
from core.storage import SqliteStorage

pytestmark = pytest.mark.e2e
REPO = Path(__file__).resolve().parents[2]
YAML = "name: refunds\nprovider: http://agent\n"
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def eva(cwd, *args):
    env = {**os.environ, "PYTHONPATH": str(REPO), "COLUMNS": "200"}
    return subprocess.run(
        [sys.executable, "-m", "cli.main", *args],
        check=False, capture_output=True, text=True, cwd=cwd, env=env,
    )


def _seed(tmp_path):
    st = SqliteStorage(f"sqlite:///{tmp_path}/.eva/state.db")
    cv = st.save_contract_version("refunds", YAML, contract_hash(YAML))
    ret = Artifact(
        artifact_id="ret1", kind="retrieval", content_type="text/plain",
        storage_backend="inline", text_content="policy: 30 days", created_at=NOW)
    st.save_invocation(
        Invocation(
            invocation_id="with-cv", source="contract_invoke", target="t",
            contract_name="refunds", started_at=NOW, status="pass",
            retrieval_artifact_id="ret1",
            metadata_json=json.dumps({"contract_version_id": cv.contract_version_id}),
        ), [], [ret])
    st.save_invocation(
        Invocation(invocation_id="plain", source="gateway_proxy", target="t",
                   started_at=NOW, status="pass"), [], [])
    return cv


def test_show_lists_contract_version_and_retrieval(tmp_path):
    cv = _seed(tmp_path)
    r = eva(tmp_path, "invocations", "show", "--id", "with-cv")
    assert r.returncode == 0, r.stderr
    assert f"Contract version: {cv.contract_version_id}" in r.stdout
    assert f"Contract hash:    {cv.contract_hash}" in r.stdout
    assert "Retrieval" in r.stdout and "policy: 30 days" in r.stdout


def test_show_without_versions_prints_nothing_extra(tmp_path):
    _seed(tmp_path)
    r = eva(tmp_path, "invocations", "show", "--id", "plain")
    assert r.returncode == 0, r.stderr
    assert "Contract version" not in r.stdout and "Contract hash" not in r.stdout
    assert "Retrieval" not in r.stdout
