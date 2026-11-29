"""Unit tests for single-turn HTTP URL target JSON envelope parsing and metadata propagation."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Callable

import pytest

from cli.main import _build_call_agent
from core.chat_targets import ChatResult, ChatToolCall, parse_url_target_response
from core.dataset import Dataset
from core.models import Score
from core.plugins import EvaPlugin, EvaSpec, make_manager
from core.query import get_invocation_detail, list_invocations
from core.runner import Runner
from core.storage import SqliteStorage


class _LocalURLServer:
    """Minimal HTTP server returning custom (status, content_type, body) per POST."""

    def __init__(self, handler: Callable[[dict[str, Any]], tuple[int, str | None, str]]) -> None:
        self._handler = handler
        self.requests: list[dict[str, Any]] = []
        self._server: HTTPServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "_LocalURLServer":
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8") if length else "{}"
                body = json.loads(raw)
                parent.requests.append(body)
                status, content_type, reply = parent._handler(body)
                data = reply.encode("utf-8")
                self.send_response(status)
                if content_type is not None:
                    self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_: Any) -> None:
        assert self._server is not None and self._thread is not None
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    @property
    def url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address
        return f"http://{host}:{port}/invoke"


@pytest.mark.parametrize(
    "content_type",
    [
        "application/json",
        "application/json; charset=utf-8",
        "application/vnd.agent+json",
        "text/json",
        None,
        "",
    ],
)
def test_parse_url_target_response_parses_json_content_types(content_type: str | None) -> None:
    raw = json.dumps({"output": "hello"})
    res = parse_url_target_response(raw, content_type)
    assert isinstance(res, ChatResult)
    assert res.text == "hello"


@pytest.mark.parametrize(
    "content_type",
    [
        "text/plain",
        "text/plain; charset=utf-8",
        "text/html",
    ],
)
def test_parse_url_target_response_respects_non_json_content_type(content_type: str) -> None:
    raw = json.dumps({"output": "hello"})
    assert parse_url_target_response(raw, content_type) == raw


@pytest.mark.asyncio
async def test_single_turn_url_target_parses_json_envelope_and_metadata() -> None:
    envelope = {
        "output": "Paris is sunny.",
        "retrieval_context": "Weather report: Paris 22C sunny.",
        "model": "gpt-4o",
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        "tool_calls": [{"name": "get_weather", "args": {"city": "Paris"}}],
    }

    with _LocalURLServer(
        lambda _body: (200, "application/json; charset=utf-8", json.dumps(envelope))
    ) as srv:
        ds = Dataset(name="single_json", target=srv.url)
        call_agent = _build_call_agent(ds)
        res = await call_agent("weather in Paris?", srv.url)

    assert srv.requests == [{"input": "weather in Paris?"}]
    assert isinstance(res, ChatResult)
    assert res.text == "Paris is sunny."
    assert res.retrieval_context == "Weather report: Paris 22C sunny."
    assert res.model == "gpt-4o"
    assert res.usage == {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    assert res.tool_calls == [ChatToolCall(name="get_weather", args={"city": "Paris"})]


@pytest.mark.asyncio
async def test_single_turn_url_target_preserves_plain_text_and_non_envelope_json() -> None:
    plain_json_literal = json.dumps({"output": "literal text"})
    non_envelope_json = json.dumps({"status": "ok", "count": 2})

    with _LocalURLServer(lambda _body: (200, "text/plain", "hello plain")) as srv_plain:
        ds = Dataset(name="plain", target=srv_plain.url)
        assert await _build_call_agent(ds)("hi", srv_plain.url) == "hello plain"

    with _LocalURLServer(lambda _body: (200, "text/plain", plain_json_literal)) as srv_lit:
        ds = Dataset(name="lit", target=srv_lit.url)
        assert await _build_call_agent(ds)("hi", srv_lit.url) == plain_json_literal

    with _LocalURLServer(lambda _body: (200, "application/json", non_envelope_json)) as srv_obj:
        ds = Dataset(name="obj", target=srv_obj.url)
        assert await _build_call_agent(ds)("hi", srv_obj.url) == non_envelope_json


@pytest.mark.asyncio
async def test_runner_single_turn_json_envelope_vs_plain_text_exact_match_plugin() -> None:
    seen: list[str] = []

    class ExactHelloPlugin(EvaPlugin):
        @EvaSpec.hook_impl
        def run_eval(self, response: str, context: dict) -> Score:
            seen.append(response)
            ok = response == "hello"
            return Score(
                value=1.0 if ok else 0.0,
                reason=None if ok else f"got {response!r}",
                metadata={"evaluator_id": "exact_hello"},
            )

    with _LocalURLServer(
        lambda _body: (200, "application/json", json.dumps({"output": "hello"}))
    ) as json_srv:
        ds_json = Dataset.model_validate(
            {
                "name": "json_echo",
                "target": json_srv.url,
                "evaluators": [{"name": "exact_hello", "mode": "binary"}],
                "tests": [{"id": "c1", "input": "hello"}],
            }
        )
        pm = make_manager()
        pm.register(ExactHelloPlugin())
        storage = SqliteStorage("sqlite:///:memory:")
        run_json = await Runner(
            pm=pm, call_agent=_build_call_agent(ds_json), storage=storage
        ).execute(ds_json)

        assert run_json.passed is True
        assert run_json.results[0].score.value == 1.0
        assert seen[-1] == "hello"
        invs = list_invocations(storage, run_id=run_json.run_id)
        assert len(invs) == 1
        assert storage.get_usage_records(invs[0].invocation_id) == []

    with _LocalURLServer(lambda _body: (200, "text/plain", "hello")) as plain_srv:
        ds_plain = Dataset.model_validate(
            {
                "name": "plain_echo",
                "target": plain_srv.url,
                "evaluators": [{"name": "exact_hello", "mode": "binary"}],
                "tests": [{"id": "c1", "input": "hello"}],
            }
        )
        pm2 = make_manager()
        pm2.register(ExactHelloPlugin())
        run_plain = await Runner(pm=pm2, call_agent=_build_call_agent(ds_plain)).execute(ds_plain)
        assert run_plain.passed is True
        assert run_plain.results[0].score.value == 1.0
        assert seen[-1] == "hello"


@pytest.mark.asyncio
async def test_runner_single_turn_url_envelope_propagates_retrieval_tools_model_usage() -> None:
    captured_ctx: list[dict[str, Any]] = []

    class CapturePlugin(EvaPlugin):
        @EvaSpec.hook_impl
        def run_eval(self, response: str, context: dict) -> Score:
            captured_ctx.append(context)
            return Score(value=1.0, metadata={"evaluator_id": "capture"})

    envelope = {
        "output": "Order #42 shipped.",
        "retrieval_context": "Order #42 status: shipped",
        "model": "gpt-4o",
        "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
        "tool_calls": [{"name": "lookup_order", "args": {"order_id": "42"}}],
    }

    with _LocalURLServer(
        lambda _body: (200, "application/json", json.dumps(envelope))
    ) as srv:
        ds = Dataset.model_validate(
            {
                "name": "full_envelope",
                "target": srv.url,
                "evaluators": [{"name": "capture", "mode": "binary"}],
                "tests": [{"id": "t1", "input": "status of order 42?"}],
            }
        )
        pm = make_manager()
        pm.register(CapturePlugin())
        storage = SqliteStorage("sqlite:///:memory:")
        run = await Runner(
            pm=pm, call_agent=_build_call_agent(ds), storage=storage
        ).execute(ds)

    assert run.passed is True
    assert len(captured_ctx) == 1
    assert captured_ctx[0]["retrieval_context"] == "Order #42 status: shipped"
    assert len(captured_ctx[0]["tool_events"]) == 1
    assert captured_ctx[0]["tool_events"][0].tool_name == "lookup_order"

    invs = list_invocations(storage, run_id=run.run_id)
    assert len(invs) == 1
    inv = invs[0]
    assert inv.model == "gpt-4o"
    detail = get_invocation_detail(storage, inv.invocation_id)
    artifacts_by_kind = {a.kind: a for a in detail["artifacts"]}
    assert artifacts_by_kind["response"].text_content == "Order #42 shipped."
    assert artifacts_by_kind["retrieval"].text_content == "Order #42 status: shipped"
    assert len(detail["tool_calls"]) == 1
    assert detail["tool_calls"][0].tool_name == "lookup_order"
    usage_rows = storage.get_usage_records(inv.invocation_id)
    assert len(usage_rows) == 1
    assert usage_rows[0].model == "gpt-4o"
    assert usage_rows[0].provider == "openai"
    assert usage_rows[0].total_tokens == 30
    assert usage_rows[0].estimated_cost_usd is not None
