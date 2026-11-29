"""Multi-turn message history support for ChatProvider and HTTP URL targets."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from cli.main import _build_call_agent
from core.chat_targets import (
    ChatProvider,
    ChatResult,
    ChatTarget,
    ChatToolCall,
    build_provider,
    parse_url_target_response,
)
from core.dataset import Dataset
from tests.fake_chat_server import FakeChatServer


WEATHER = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Current weather",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    },
}


class _FakeURLAgentServer:
    def __init__(self, handler_fn):
        self.handler_fn = handler_fn
        self.requests: list[dict] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(n)
                body = json.loads(raw or b"{}")
                outer.requests.append(
                    {"path": self.path, "headers": dict(self.headers), "body": body}
                )
                status, content_type, resp_text = outer.handler_fn(body)
                data = resp_text.encode()
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        self._t = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/agent"

    def __enter__(self):
        self._t.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def _openai(base_url: str, **kw):
    return build_provider(
        ChatTarget(provider="openai", base_url=f"{base_url}/v1", model="m1", **kw)
    )


def _anthropic(base_url: str, **kw):
    return build_provider(
        ChatTarget(provider="anthropic", base_url=base_url, model="claude-x", **kw)
    )


def test_chat_result_retrieval_context_defaults_none():
    assert ChatResult(text="hi").retrieval_context is None
    assert ChatResult(text="hi", retrieval_context="doc1").retrieval_context == "doc1"


def test_openai_build_messages_request_empty_raises():
    prov = _openai("http://localhost:9999")
    with pytest.raises(ValueError):
        prov.build_messages_request([])


def test_openai_build_messages_request_multiturn_and_params(monkeypatch):
    monkeypatch.setenv("OAI_KEY", "secret-key")
    prov = _openai(
        "http://localhost:9999",
        api_key_env="OAI_KEY",
        max_tokens=128,
        temperature=0.1,
        top_p=0.95,
    )
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "weather in Paris?"},
    ]
    url, headers, payload = prov.build_messages_request(
        history, tools=[WEATHER], tool_choice="required"
    )
    assert url == "http://localhost:9999/v1/chat/completions"
    assert headers["Authorization"] == "Bearer secret-key"
    assert payload == {
        "model": "m1",
        "messages": history,
        "max_tokens": 128,
        "temperature": 0.1,
        "top_p": 0.95,
        "tools": [WEATHER],
        "tool_choice": "required",
    }


def test_openai_build_messages_request_system_prepend():
    prov = _openai("http://localhost:9999", system="base sys")
    history = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "q2"},
    ]
    _, _, payload = prov.build_messages_request(history)
    assert payload["messages"] == [
        {"role": "system", "content": "base sys"},
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "q2"},
    ]
    assert len(history) == 3  # caller list not mutated


def test_openai_build_messages_request_system_merges_with_leading_system():
    prov = _openai("http://localhost:9999", system="target sys")
    history = [
        {"role": "system", "content": "case sys"},
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "q2"},
    ]
    _, _, payload = prov.build_messages_request(history)
    assert payload["messages"] == [
        {"role": "system", "content": "target sys\n\ncase sys"},
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "q2"},
    ]
    assert history[0]["content"] == "case sys"  # caller dict not mutated


@pytest.mark.asyncio
async def test_openai_complete_messages_roundtrip():
    history = [
        {"role": "user", "content": "turn 1"},
        {"role": "assistant", "content": "reply 1"},
        {"role": "user", "content": "turn 2"},
    ]
    with FakeChatServer(lambda p: {"content": f"echo:{p}"}) as srv:
        res = await _openai(srv.url, system="sys").complete_messages(history)
    assert res.text == "echo:turn 2"
    assert res.provider == "openai"
    assert res.model == "m1"
    assert res.latency_ms is not None and res.latency_ms >= 0
    assert srv.requests[0]["body"]["messages"] == [
        {"role": "system", "content": "sys"},
        *history,
    ]


def test_anthropic_build_messages_request_empty_raises(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ak")
    prov = _anthropic("http://localhost:9999")
    with pytest.raises(ValueError):
        prov.build_messages_request([])


def test_anthropic_build_messages_request_system_merge_and_params(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ak")
    prov = _anthropic(
        "http://localhost:9999",
        system="target sys",
        max_tokens=256,
        temperature=0.2,
        top_p=0.8,
    )
    history = [
        {"role": "system", "content": "sys 1"},
        {"role": "user", "content": "u1"},
        {"role": "system", "content": "sys 2"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
    ]
    url, headers, payload = prov.build_messages_request(
        history,
        tools=[WEATHER],
        tool_choice={"type": "function", "function": {"name": "get_weather"}},
    )
    assert url == "http://localhost:9999/v1/messages"
    assert headers["x-api-key"] == "ak"
    assert headers["anthropic-version"] == "2023-06-01"
    assert payload["system"] == "target sys\n\nsys 1\n\nsys 2"
    assert payload["max_tokens"] == 256
    assert payload["temperature"] == 0.2
    assert payload["top_p"] == 0.8
    assert payload["tools"] == [
        {
            "name": "get_weather",
            "description": "Current weather",
            "input_schema": WEATHER["function"]["parameters"],
        }
    ]
    assert payload["tool_choice"] == {"type": "tool", "name": "get_weather"}
    assert payload["messages"] == [
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
    ]


def test_anthropic_build_messages_request_merges_consecutive_same_role(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ak")
    prov = _anthropic("http://localhost:9999")
    history = [
        {"role": "user", "content": "u1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a1"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "u3"},
    ]
    _, _, payload = prov.build_messages_request(history)
    assert "system" not in payload
    assert payload["messages"] == [
        {"role": "user", "content": "u1\n\nu2"},
        {"role": "assistant", "content": "a1\n\na2"},
        {"role": "user", "content": "u3"},
    ]


def test_anthropic_build_messages_request_leading_assistant_prepends_continue(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ak")
    prov = _anthropic("http://localhost:9999")
    history = [
        {"role": "assistant", "content": "opening"},
        {"role": "user", "content": "reply"},
    ]
    _, _, payload = prov.build_messages_request(history)
    assert payload["messages"] == [
        {"role": "user", "content": "[continue]"},
        {"role": "assistant", "content": "opening"},
        {"role": "user", "content": "reply"},
    ]


@pytest.mark.asyncio
async def test_anthropic_complete_messages_roundtrip(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ak")
    history = [
        {"role": "system", "content": "case sys"},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "u1"},
        {"role": "user", "content": "u2"},
    ]
    with FakeChatServer(lambda p: {"content": f"ans:{p}", "thinking": "thought"}) as srv:
        res = await _anthropic(srv.url, system="base sys").complete_messages(history)
    assert res.text == "ans:u1\n\nu2"
    assert res.reasoning == "thought"
    assert res.provider == "anthropic"
    assert res.model == "claude-x"
    body = srv.requests[0]["body"]
    assert body["system"] == "base sys\n\ncase sys"
    assert body["messages"] == [
        {"role": "user", "content": "[continue]"},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "u1\n\nu2"},
    ]


@pytest.mark.asyncio
async def test_custom_provider_overriding_build_request_stays_compatible():
    class Custom(ChatProvider):
        name = "custom"

        def build_request(self, prompt: str, tools=None, tool_choice=None):
            return (
                f"{self.target.resolved_base_url}/chat/completions",
                {"Content-Type": "application/json"},
                {"model": self.target.model, "messages": [{"role": "user", "content": prompt}]},
            )

        def parse_response(self, body: dict) -> ChatResult:
            return ChatResult(text=body["choices"][0]["message"]["content"])

    with FakeChatServer(lambda p: {"content": f"ok:{p}"}) as srv:
        t = ChatTarget(provider="openai", base_url=f"{srv.url}/v1", model="m1")
        res = await Custom(t).complete("hello")
    assert res.text == "ok:hello"
    assert res.provider == "custom"


def test_parse_url_target_response_plain_text():
    assert parse_url_target_response("plain answer", "text/plain") == "plain answer"


def test_parse_url_target_response_json_without_output_returns_raw_text():
    raw = json.dumps({"answer": "hi", "model": "m1"})
    assert parse_url_target_response(raw, "application/json") == raw

    non_str_output = json.dumps({"output": 123})
    assert parse_url_target_response(non_str_output, "application/json") == non_str_output


def test_parse_url_target_response_json_with_output_tools_retrieval_model_usage():
    raw = json.dumps(
        {
            "output": "Paris is sunny.",
            "retrieval_context": "Weather report: Paris 22C sunny.",
            "model": "gpt-4o",
            "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
            "tool_calls": [
                {"name": "lookup", "args": {"q": "Paris"}},
                {
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "arguments": '{"city": "Paris"}',
                    },
                },
            ],
        }
    )
    res = parse_url_target_response(raw, "application/json")
    assert isinstance(res, ChatResult)
    assert res.text == "Paris is sunny."
    assert res.retrieval_context == "Weather report: Paris 22C sunny."
    assert res.model == "gpt-4o"
    assert res.usage == {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18}
    assert res.tool_calls == [
        ChatToolCall(name="lookup", args={"q": "Paris"}, raw_args=None),
        ChatToolCall(name="get_weather", args={"city": "Paris"}, raw_args=None),
    ]


@pytest.mark.asyncio
async def test_url_call_agent_multiturn_payload_and_structured_response():
    def handle(body):
        return (
            200,
            "application/json",
            json.dumps(
                {
                    "output": f"got:{body['input']}:{len(body['messages'])}",
                    "retrieval_context": "ctx-1",
                    "tool_calls": [{"name": "search", "args": {"k": "v"}}],
                }
            ),
        )

    history = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "ack"},
        {"role": "user", "content": "second"},
    ]
    with _FakeURLAgentServer(handle) as srv:
        ds = Dataset(name="d", target=srv.url)
        call_agent = _build_call_agent(ds)
        res = await call_agent("second", srv.url, messages=history)
        res_fallback = await call_agent("", srv.url, messages=history)

    assert srv.requests[0]["body"] == {"input": "second", "messages": history}
    assert srv.requests[1]["body"] == {"input": "second", "messages": history}
    assert isinstance(res, ChatResult)
    assert res.text == "got:second:3"
    assert res.retrieval_context == "ctx-1"
    assert res.tool_calls == [ChatToolCall(name="search", args={"k": "v"})]
    assert isinstance(res_fallback, ChatResult)
    assert res_fallback.text == "got:second:3"


@pytest.mark.asyncio
async def test_url_call_agent_single_turn_payload_and_json_envelope_response():
    raw_reply = json.dumps({"output": "unwrapped json reply"})
    with _FakeURLAgentServer(lambda b: (200, "application/json", raw_reply)) as srv:
        ds = Dataset(name="d", target=srv.url)
        call_agent = _build_call_agent(ds)
        res = await call_agent("hello", srv.url)

    assert srv.requests[0]["body"] == {"input": "hello"}
    assert isinstance(res, ChatResult)
    assert res.text == "unwrapped json reply"

    with _FakeURLAgentServer(lambda b: (200, "text/plain", "plain reply")) as srv_plain:
        ds_plain = Dataset(name="d", target=srv_plain.url)
        res_plain = await _build_call_agent(ds_plain)("hello", srv_plain.url)

    assert srv_plain.requests[0]["body"] == {"input": "hello"}
    assert res_plain == "plain reply"


@pytest.mark.asyncio
async def test_chat_call_agent_dispatches_single_and_multiturn():
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "yo"},
        {"role": "user", "content": "bye"},
    ]
    with FakeChatServer(lambda p: {"content": f"reply:{p}"}) as srv:
        ds = Dataset(
            name="d",
            target={"provider": "openai", "base_url": f"{srv.url}/v1", "model": "m1"},
        )
        call_agent = _build_call_agent(ds)
        r_single = await call_agent("one", ds.target)
        r_multi = await call_agent("bye", ds.target, messages=history)

    assert r_single.text == "reply:one"
    assert srv.requests[0]["body"]["messages"] == [{"role": "user", "content": "one"}]
    assert r_multi.text == "reply:bye"
    assert srv.requests[1]["body"]["messages"] == history
