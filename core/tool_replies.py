# core/tool_replies.py
"""Scripted tool replies for stepwise chat-target runs.

A case may carry ``tool_replies``: the replies the model receives for the
tool calls it makes. They are data. Nothing is executed or evaluated::

    tool_replies:
      max_steps: 8              # model turns (default 8)
      default: {content: "ok"}  # for a call no rule matches
      rules:                    # first match wins, top to bottom
        - tool: run_tests
          when: {nth: 1}        # 1st call to this tool (1-based)
          reply: {content: "3 failed"}
        - tool: run_tests
          when: {after: [apply_fix]}   # every listed tool called earlier
          reply: {content: "all passed"}
        - tool: deploy
          when: {arg_contains: {env: "prod"}}   # case-insensitive substring
          reply: {error: "permission denied"}

``when`` keys combine with AND; a rule without ``when`` always matches.
``ReplyScript`` holds the per-case state (call counts) and picks the reply.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

NO_REPLY_ERROR = "unknown tool or no reply scripted"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ToolReply(_Strict):
    content: Any = None
    error: str | None = None

    @model_validator(mode="after")
    def _one_of(self) -> "ToolReply":
        has = self.model_fields_set & {"content", "error"}
        if len(has) != 1:
            raise ValueError("a reply needs exactly one of content or error")
        return self


class ReplyWhen(_Strict):
    nth: int | None = Field(default=None, ge=1)
    after: list[str] | None = None
    arg_contains: dict[str, str] | None = None

    @model_validator(mode="after")
    def _names(self) -> "ReplyWhen":
        if self.after is not None and not all(
            isinstance(n, str) and n for n in self.after
        ):
            raise ValueError("after must list tool names")
        return self


class ReplyRule(_Strict):
    tool: str
    when: ReplyWhen | None = None
    reply: ToolReply


class ToolReplies(_Strict):
    max_steps: int = Field(default=8, ge=1)
    default: ToolReply | None = None
    rules: list[ReplyRule] = []

    def check_tools(self, names: set[str]) -> None:
        """Every tool a rule names must be offered in the case's ``tools``."""
        for i, rule in enumerate(self.rules, 1):
            named = [rule.tool, *((rule.when.after or []) if rule.when else [])]
            for n in named:
                if n not in names:
                    raise ValueError(
                        f"tool_replies rule {i} names tool {n!r}, "
                        "which is not in tools"
                    )


def tool_names(tools: list[dict]) -> set[str]:
    out = set()
    for t in tools:
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        if isinstance(fn.get("name"), str):
            out.add(fn["name"])
    return out


@dataclass
class ScriptedReply:
    text: str
    is_error: bool = False


def _render(reply: ToolReply) -> ScriptedReply:
    if reply.error is not None:
        return ScriptedReply(reply.error, True)
    c = reply.content
    return ScriptedReply(c if isinstance(c, str) else json.dumps(c))


class ReplyScript:
    """Per-case matcher: call ``reply_for`` once per call, in log order."""

    def __init__(self, spec: ToolReplies):
        self.spec = spec
        self._count: dict[str, int] = {}

    def reply_for(self, call: Any) -> ScriptedReply:
        n = self._count.get(call.name, 0) + 1
        called = set(self._count)  # tools called BEFORE this call
        self._count[call.name] = n
        for rule in self.spec.rules:
            if rule.tool == call.name and self._matches(rule.when, n, called, call):
                return _render(rule.reply)
        if self.spec.default is not None:
            return _render(self.spec.default)
        return ScriptedReply(NO_REPLY_ERROR, True)

    @staticmethod
    def _matches(when: ReplyWhen | None, n: int, called: set[str], call: Any) -> bool:
        if when is None:
            return True
        if when.nth is not None and when.nth != n:
            return False
        if when.after and not set(when.after) <= called:
            return False
        for arg, needle in (when.arg_contains or {}).items():
            got = call.args.get(arg)
            if not isinstance(got, str) or needle.casefold() not in got.casefold():
                return False
        return True
