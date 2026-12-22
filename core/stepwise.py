# core/stepwise.py
"""Stepwise chat target: the model sees scripted tool results and continues.

Loop: send the request and tools; when the reply has tool calls, record them,
append the assistant turn and one result per call (scripted, never executed)
and ask again; stop on a reply without a tool call (``no_tool_call``) or after
``max_steps`` model turns (``max_steps``). ``tool_choice`` applies to the first
turn only: a forcing choice would otherwise keep the model calling tools.

Wire shapes for the assistant turn and the tool results:

* openai-compatible: the assistant message carries ``tool_calls`` (each with
  its ``id``); each result is a ``{"role": "tool", "tool_call_id", "content"}``
  message. Chat Completions has no error flag, so a failed tool's content is
  ``"Error: <message>"``.
  https://platform.openai.com/docs/guides/function-calling
* anthropic: the assistant message holds ``tool_use`` blocks; ALL results of
  that turn go in ONE following user message as ``tool_result`` blocks
  (``tool_use_id``, ``content``, ``is_error: true`` on failure).
  https://docs.anthropic.com/en/docs/build-with-claude/tool-use
"""
from __future__ import annotations

import json
from contextlib import nullcontext
from typing import Any

from core.chat_targets import ChatResult, ChatToolCall, TargetError, ToolStep
from core.tool_hook import ToolHook
from core.tool_replies import ReplyScript, ScriptedReply, ToolReplies


def _call_id(call: ChatToolCall, turn: int, i: int) -> str:
    return call.id or f"call_{turn}_{i}"


def _openai_messages(
    result: ChatResult, steps: list[ToolStep], ids: list[str]
) -> list[dict]:
    assistant = {
        "role": "assistant",
        "content": result.text or None,
        "tool_calls": [
            {
                "id": cid,
                "type": "function",
                "function": {
                    "name": s.call.name,
                    "arguments": s.call.raw_args
                    if s.call.raw_args is not None
                    else json.dumps(s.call.args),
                },
            }
            for cid, s in zip(ids, steps)
        ],
    }
    tools = [
        {
            "role": "tool",
            "tool_call_id": cid,
            "content": f"Error: {s.reply}" if s.is_error else s.reply,
        }
        for cid, s in zip(ids, steps)
    ]
    return [assistant, *tools]


def _anthropic_messages(
    result: ChatResult, steps: list[ToolStep], ids: list[str]
) -> list[dict]:
    blocks: list[dict[str, Any]] = []
    if result.text:
        blocks.append({"type": "text", "text": result.text})
    blocks += [
        {"type": "tool_use", "id": cid, "name": s.call.name, "input": s.call.args}
        for cid, s in zip(ids, steps)
    ]
    results = []
    for cid, s in zip(ids, steps):
        block: dict[str, Any] = {
            "type": "tool_result", "tool_use_id": cid, "content": s.reply,
        }
        if s.is_error:
            block["is_error"] = True
        results.append(block)
    return [
        {"role": "assistant", "content": blocks},
        {"role": "user", "content": results},
    ]


_SHAPES = {"openai": _openai_messages, "anthropic": _anthropic_messages}


def _add(total: dict[str, int], usage: dict[str, int]) -> None:
    for k, v in usage.items():
        total[k] = total.get(k, 0) + v


async def run_stepwise(
    provider: Any,
    prompt: str,
    tools: list[dict] | None,
    tool_choice: str | dict | None,
    spec: ToolReplies,
    client: Any = None,
) -> ChatResult:
    shape = _SHAPES.get(provider.name)
    if shape is None:
        raise TargetError(
            f"provider {provider.name!r} does not support tool_replies "
            f"(supported: {', '.join(sorted(_SHAPES))})"
        )
    script = ReplyScript(spec)
    argv = provider.target.tool_hook
    with ToolHook(argv) if argv else nullcontext() as hook:
        return await _loop(
            provider, shape, script, hook, prompt, tools, tool_choice, spec, client)


async def _reply(
    script: ReplyScript, hook: ToolHook | None, call: ChatToolCall
) -> tuple[ScriptedReply, bool]:
    """(reply, blocked). A blocked call does not advance the script."""
    if hook is None:
        return script.reply_for(call), False
    refusal = await hook.before(call)
    if refusal is not None:
        return ScriptedReply(refusal, True), True
    return await hook.after(call, script.reply_for(call)), False


async def _loop(
    provider: Any,
    shape: Any,
    script: ReplyScript,
    hook: ToolHook | None,
    prompt: str,
    tools: list[dict] | None,
    tool_choice: str | dict | None,
    spec: ToolReplies,
    client: Any,
) -> ChatResult:
    messages: list[dict] = [{"role": "user", "content": prompt}]
    steps: list[ToolStep] = []
    usage: dict[str, int] = {}
    latency = 0
    last: ChatResult | None = None
    stop = "max_steps"
    for turn in range(spec.max_steps):
        last = await provider.complete_messages(
            messages, client=client, tools=tools,
            tool_choice=tool_choice if turn == 0 else None,
        )
        _add(usage, last.usage)
        latency += last.latency_ms or 0
        if not last.tool_calls:
            stop = "no_tool_call"
            break
        turn_steps = []
        for call in last.tool_calls:
            r, blocked = await _reply(script, hook, call)
            turn_steps.append(ToolStep(
                call=call, turn_index=turn, step_index=len(steps) + len(turn_steps),
                reply=r.text, is_error=r.is_error, blocked=blocked,
            ))
        steps += turn_steps
        ids = [_call_id(s.call, turn, i) for i, s in enumerate(turn_steps)]
        messages += shape(last, turn_steps, ids)
    assert last is not None  # max_steps >= 1
    return ChatResult(
        text=last.text,
        reasoning=last.reasoning,
        provider=last.provider,
        model=last.model,
        usage=usage,
        latency_ms=latency,
        finish_reason=last.finish_reason,
        tool_calls=[s.call for s in steps],
        tool_steps=steps,
        stop_reason=stop,
    )
