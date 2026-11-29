"""Unit tests for HTTP URL target --timeout-s handling and httpx error conversion."""
from __future__ import annotations

import json
import textwrap

import httpx
import pytest
from typer.testing import CliRunner

from cli.main import _build_call_agent, app
from core.chat_targets import TargetError
from core.dataset import ConversationDataset, Dataset
from core.plugins import make_manager
from core.query import get_invocation_detail, list_invocations
from core.runner import Runner
from core.storage import SqliteStorage


class _RecordingAsyncClient:
    """Fake httpx.AsyncClient capturing timeout and delegating post()."""

    def __init__(self, *, recorded_timeouts: list, post_fn):
        self._recorded_timeouts = recorded_timeouts
        self._post_fn = post_fn

    def __call__(self, *args, **kwargs):
        self._recorded_timeouts.append(kwargs.get("timeout"))
        post_fn = self._post_fn

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url: str, json: dict | None = None, **post_kw):
                return await post_fn(url, json=json, **post_kw)

        return _Client()


class _FakeResp:
    def __init__(self, text: str, content_type: str = "application/json") -> None:
        self.text = text
        self.headers = {"content-type": content_type}


@pytest.mark.asyncio
async def test_url_call_agent_single_turn_timeout_default_and_override(monkeypatch):
    timeouts: list = []

    async def fake_post(url, json=None, **kw):
        return _FakeResp("ok", "text/plain")

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _RecordingAsyncClient(recorded_timeouts=timeouts, post_fn=fake_post),
    )

    ds = Dataset(name="d", target="http://127.0.0.1:9999/chat")

    call_default = _build_call_agent(ds)
    assert await call_default("hello", ds.target) == "ok"

    call_custom = _build_call_agent(ds, timeout_s=120.0)
    assert await call_custom("hello", ds.target) == "ok"

    assert timeouts == [30.0, 120.0]


@pytest.mark.asyncio
async def test_url_call_agent_multiturn_timeout_default_and_override(monkeypatch):
    timeouts: list = []

    async def fake_post(url, json=None, **kw):
        return _FakeResp('{"output": "reply"}')

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _RecordingAsyncClient(recorded_timeouts=timeouts, post_fn=fake_post),
    )

    ds = Dataset(name="d", target="http://127.0.0.1:9999/chat")
    history = [{"role": "user", "content": "hi"}]

    call_default = _build_call_agent(ds)
    res_default = await call_default("hi", ds.target, messages=history)
    assert res_default.text == "reply"

    call_custom = _build_call_agent(ds, timeout_s=95.5)
    res_custom = await call_custom("hi", ds.target, messages=history)
    assert res_custom.text == "reply"

    assert timeouts == [30.0, 95.5]


@pytest.mark.asyncio
async def test_chat_call_agent_respects_timeout_override_and_default(monkeypatch):
    timeouts: list = []

    async def fake_post(url, json=None, **kw):
        class _ChatResp:
            status_code = 200
            text = '{"choices":[{"message":{"content":"ok"}}]}'

            def json(self):
                return {"choices": [{"message": {"content": "ok"}}]}

        return _ChatResp()

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _RecordingAsyncClient(recorded_timeouts=timeouts, post_fn=fake_post),
    )

    ds = Dataset(
        name="d",
        target={
            "provider": "openai",
            "base_url": "http://127.0.0.1:9999/v1",
            "model": "m1",
            "timeout_s": 77.0,
        },
    )

    call_default = _build_call_agent(ds)
    assert (await call_default("hi", ds.target)).text == "ok"

    call_override = _build_call_agent(ds, timeout_s=45.0)
    assert (await call_override("hi", ds.target)).text == "ok"

    assert timeouts == [77.0, 45.0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        httpx.ReadTimeout("read timed out"),
        httpx.TimeoutException("timed out"),
        httpx.ConnectError("connection refused"),
        httpx.HTTPError("transport boom"),
    ],
)
async def test_url_call_agent_single_turn_converts_httpx_errors_to_target_error(
    monkeypatch, exc
):
    timeouts: list = []

    async def failing_post(url, json=None, **kw):
        raise exc

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _RecordingAsyncClient(recorded_timeouts=timeouts, post_fn=failing_post),
    )

    ds = Dataset(name="d", target="http://127.0.0.1:9999/chat")
    call_agent = _build_call_agent(ds, timeout_s=15.0)

    with pytest.raises(TargetError, match=f"{type(exc).__name__}: {exc}") as ei:
        await call_agent("hello", ds.target)

    assert ei.value.__cause__ is exc
    assert timeouts == [15.0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        httpx.ReadTimeout("read timed out"),
        httpx.TimeoutException("timed out"),
        httpx.ConnectError("connection refused"),
        httpx.HTTPError("transport boom"),
    ],
)
async def test_url_call_agent_multiturn_converts_httpx_errors_to_target_error(
    monkeypatch, exc
):
    timeouts: list = []

    async def failing_post(url, json=None, **kw):
        raise exc

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _RecordingAsyncClient(recorded_timeouts=timeouts, post_fn=failing_post),
    )

    ds = Dataset(name="d", target="http://127.0.0.1:9999/chat")
    call_agent = _build_call_agent(ds, timeout_s=15.0)
    history = [{"role": "user", "content": "hello"}]

    with pytest.raises(TargetError, match=f"{type(exc).__name__}: {exc}") as ei:
        await call_agent("hello", ds.target, messages=history)

    assert ei.value.__cause__ is exc
    assert timeouts == [15.0]


@pytest.mark.asyncio
async def test_runner_records_upstream_error_on_url_timeout_and_continues(monkeypatch):
    timeouts: list = []

    async def flaky_post(url, json=None, **kw):
        if json and json.get("input") == "slow-case":
            raise httpx.ReadTimeout("model cold load timed out")
        return _FakeResp("hello world", "text/plain")

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _RecordingAsyncClient(recorded_timeouts=timeouts, post_fn=flaky_post),
    )

    ds = Dataset(
        name="timeout_suite",
        target="http://127.0.0.1:9999/chat",
        evaluators=[{"name": "contains", "substring": "hello"}],
        tests=[
            {"id": "case-1", "input": "slow-case"},
            {"id": "case-2", "input": "fast-case"},
        ],
    )
    storage = SqliteStorage("sqlite:///:memory:")
    call_agent = _build_call_agent(ds, timeout_s=60.0)
    run = await Runner(pm=make_manager(), call_agent=call_agent, storage=storage).execute(ds)

    assert timeouts == [60.0, 60.0]
    assert not run.passed
    by_case = {r.test_id: r for r in run.results}
    assert by_case["case-1"].evaluator == "target"
    assert not by_case["case-1"].passed
    assert "ReadTimeout" in by_case["case-1"].score.reason
    assert by_case["case-2"].evaluator == "contains"
    assert by_case["case-2"].passed

    invs = {i.test_id: i for i in list_invocations(storage, run_id=run.run_id)}
    assert invs["case-1"].status == "upstream_error"
    assert invs["case-2"].status == "pass"
    detail = get_invocation_detail(storage, invs["case-1"].invocation_id)
    meta = json.loads(detail["invocation"].metadata_json)
    assert "ReadTimeout" in meta["error"]


@pytest.mark.asyncio
async def test_runner_conversation_records_upstream_error_on_url_timeout_and_continues(
    monkeypatch,
):
    timeouts: list = []

    async def flaky_post(url, json=None, **kw):
        if json and json.get("input") == "slow-turn":
            raise httpx.ReadTimeout("turn timed out")
        return _FakeResp('{"output": "ok reply"}')

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _RecordingAsyncClient(recorded_timeouts=timeouts, post_fn=flaky_post),
    )

    ds = ConversationDataset(
        name="conv_timeout_suite",
        target="http://127.0.0.1:9999/chat",
        evaluators=[{"name": "contains", "substring": "ok"}],
        tests=[
            {"id": "conv-1", "turns": [{"role": "user", "content": "slow-turn"}]},
            {"id": "conv-2", "turns": [{"role": "user", "content": "fast-turn"}]},
        ],
    )
    storage = SqliteStorage("sqlite:///:memory:")
    call_agent = _build_call_agent(ds, timeout_s=42.0)
    run = await Runner(pm=make_manager(), call_agent=call_agent, storage=storage).execute(ds)

    assert timeouts == [42.0, 42.0]
    assert not run.passed
    by_case = {r.test_id: r for r in run.results}
    assert by_case["conv-1"].evaluator == "target"
    assert not by_case["conv-1"].passed
    assert "ReadTimeout" in by_case["conv-1"].score.reason
    assert by_case["conv-2"].evaluator == "contains"
    assert by_case["conv-2"].passed

    invs = {i.test_id: i for i in list_invocations(storage, run_id=run.run_id)}
    assert invs["conv-1"].status == "upstream_error"
    assert invs["conv-2"].status == "pass"


def _write_url_dataset(tmp_path) -> object:
    ds_file = tmp_path / "suite.yaml"
    ds_file.write_text(
        textwrap.dedent(
            """
            name: url_suite
            target: http://127.0.0.1:9999/chat
            evaluators:
              - name: contains
                substring: ok
            tests:
              - id: c1
                input: ping
            """
        ).lstrip()
    )
    return ds_file


def test_cli_accepts_target_url_with_timeout_s(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ds_file = _write_url_dataset(tmp_path)
    timeouts: list = []

    async def fake_post(url, json=None, **kw):
        return _FakeResp("ok", "text/plain")

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _RecordingAsyncClient(recorded_timeouts=timeouts, post_fn=fake_post),
    )

    res = CliRunner().invoke(
        app,
        [
            "run",
            "--dataset",
            str(ds_file),
            "--target",
            "http://127.0.0.1:8888/agent",
            "--timeout-s",
            "120",
            "--no-tui",
        ],
    )
    assert res.exit_code == 0, res.output
    assert timeouts == [120.0]


def test_cli_accepts_dataset_url_target_with_timeout_s_flag(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ds_file = _write_url_dataset(tmp_path)
    timeouts: list = []

    async def fake_post(url, json=None, **kw):
        return _FakeResp("ok", "text/plain")

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _RecordingAsyncClient(recorded_timeouts=timeouts, post_fn=fake_post),
    )

    res = CliRunner().invoke(
        app,
        [
            "run",
            "--dataset",
            str(ds_file),
            "--timeout-s",
            "75",
            "--no-tui",
        ],
    )
    assert res.exit_code == 0, res.output
    assert timeouts == [75.0]


def test_cli_accepts_dataset_chat_target_with_timeout_s_only(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ds_file = tmp_path / "chat_suite.yaml"
    ds_file.write_text(
        textwrap.dedent(
            """
            name: chat_suite
            target:
              provider: openai
              base_url: http://127.0.0.1:9999/v1
              model: m1
            evaluators:
              - name: contains
                substring: ok
            tests:
              - id: c1
                input: ping
            """
        ).lstrip()
    )
    timeouts: list = []

    async def fake_post(url, json=None, **kw):
        class _ChatResp:
            status_code = 200
            text = '{"choices":[{"message":{"content":"ok"}}]}'

            def json(self):
                return {"choices": [{"message": {"content": "ok"}}]}

        return _ChatResp()

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _RecordingAsyncClient(recorded_timeouts=timeouts, post_fn=fake_post),
    )

    res = CliRunner().invoke(
        app,
        [
            "run",
            "--dataset",
            str(ds_file),
            "--timeout-s",
            "55",
            "--no-tui",
        ],
    )
    assert res.exit_code == 0, res.output
    assert timeouts == [55.0]


def test_cli_still_rejects_target_url_combined_with_provider(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ds_file = _write_url_dataset(tmp_path)

    res = CliRunner().invoke(
        app,
        [
            "run",
            "--dataset",
            str(ds_file),
            "--target",
            "http://127.0.0.1:8888/agent",
            "--provider",
            "openai",
        ],
    )
    assert res.exit_code == 2
    assert "cannot be combined" in res.output


@pytest.mark.parametrize("bad_timeout", ["0", "-1", "-0.5", "nan", "inf"])
def test_cli_rejects_non_positive_or_non_finite_timeout_s(
    tmp_path, monkeypatch, bad_timeout
):
    monkeypatch.chdir(tmp_path)
    ds_file = _write_url_dataset(tmp_path)

    res = CliRunner().invoke(
        app,
        [
            "run",
            "--dataset",
            str(ds_file),
            "--target",
            "http://127.0.0.1:8888/agent",
            "--timeout-s",
            bad_timeout,
        ],
    )
    assert res.exit_code == 2, res.output
    assert "--timeout-s" in res.output
