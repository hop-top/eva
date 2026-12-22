# core/tool_hook.py
"""Run an agent-harness hook around the tool calls of a stepwise run.

A chat target may name a hook handler: ``tool_hook: [command, arg, ...]``. The
handler is a process that reads one JSON envelope on stdin and answers with an
exit code and, optionally, one JSON object on stdout, as harness hook handlers
do. It is called with

* ``PreToolUse`` before a call gets its scripted reply. Exit 0, or 1 with
  ``action: warn``, lets the call through; exit 2 with ``action: block``
  refuses it: the model receives
  ``message`` as a failed tool call and the call does not count as made;
* ``PostToolUse`` (or ``PostToolUseFailure``) after the reply.

``context`` in an answer is appended to the text the model receives.

``session.id`` is unique per case run and ``session.cwd`` is a temporary folder
removed afterwards, so a handler can keep state between calls.

Anything else is a target error, since a benchmark must not score the run of a
broken hook: another exit code, a decision that does not match the exit code
(an uncaught exception exits 1 and a missing script 2, both without one), exit 2
after the call, a rewrite, invalid JSON, a timeout.

A dataset is data, and this runs a command from it, so the operator must opt
in with ``EVA_ALLOW_TOOL_HOOKS=1``.
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import tempfile
import uuid
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any

from core.chat_targets import ChatToolCall, TargetError
from core.tool_replies import ScriptedReply

ALLOW_ENV = "EVA_ALLOW_TOOL_HOOKS"
TIMEOUT_S = 10.0
BLOCKED = "Blocked by hook: "


def require_allowed() -> None:
    if os.environ.get(ALLOW_ENV) != "1":
        raise ValueError(
            f"target.tool_hook runs a command named by the dataset; "
            f"set {ALLOW_ENV}=1 to allow it"
        )


class ToolHook:
    """One case run: a session id and a scratch folder. Use as a context manager."""

    def __init__(self, argv: list[str]):
        self.argv = argv

    def __enter__(self) -> "ToolHook":
        self._dir = tempfile.TemporaryDirectory(
            prefix="eva-hook-", ignore_cleanup_errors=True)
        self.session = {"id": str(uuid.uuid4()), "cwd": os.path.realpath(self._dir.name)}
        self._context = ""  # what PreToolUse said about the call in progress
        return self

    def __exit__(self, *exc: object) -> None:
        self._dir.cleanup()

    async def before(self, call: ChatToolCall) -> str | None:
        """The text of a block, or ``None`` when the call may go ahead."""
        code, out = await self._run("PreToolUse", call, {})
        if code == 2:
            return BLOCKED + str(out.get("message") or "no reason given")
        self._context = str(out.get("context") or "")
        return None

    async def after(self, call: ChatToolCall, reply: ScriptedReply) -> ScriptedReply:
        if reply.is_error:
            _, out = await self._run("PostToolUseFailure", call, {"error": reply.text})
        else:
            _, out = await self._run(
                "PostToolUse", call, {"tool_response": {"content": reply.text}})
        notes = [n for n in (self._context, str(out.get("context") or "")) if n]
        return ScriptedReply("\n\n".join([reply.text, *notes]), reply.is_error)

    async def _run(
        self, event: str, call: ChatToolCall, extra: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        if call.raw_args is not None:  # not a JSON object: args is empty
            extra = {"tool_input_raw": call.raw_args, **extra}
        envelope = {
            "nerv_version": "1.0.0-draft",
            "event": event,
            "event_id": str(uuid.uuid4()),
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            "cli": {"name": "eva", "version": "0"},
            "session": self.session,
            "payload": {"tool_name": call.name, "tool_input": call.args, **extra},
        }
        where = f"tool_hook {event} {call.name}"
        try:
            proc = await asyncio.create_subprocess_exec(
                *self.argv, cwd=self.session["cwd"], stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=True)
        except OSError as e:
            raise TargetError(f"{where}: {e}") from None
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(json.dumps(envelope).encode()), TIMEOUT_S)
        except BaseException as e:  # a cancelled run must not leave the handler behind
            # The whole group: a wrapper's children would keep the pipes open.
            with suppress(ProcessLookupError):  # handler gone, its child in another session
                os.killpg(proc.pid, signal.SIGKILL)
            if not isinstance(e, asyncio.TimeoutError):
                raise
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), 1)
            raise TargetError(f"{where}: no answer after {TIMEOUT_S:g} s") from None
        code = proc.returncode or 0
        tail = err.decode(errors="replace").strip()[-300:]
        if code == 3:
            raise TargetError(f"{where}: rewrite is not supported")
        if code not in (0, 1, 2):
            raise TargetError(f"{where}: exit {code}: {tail}")
        text = out.decode(errors="replace").strip()
        try:
            answer = json.loads(text) if text else {}
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            raise TargetError(f"{where}: stdout is not a JSON object: {text[:200]!r}")
        need = ("allow", "warn", "block")[code]
        action = answer.get("action", "allow" if code == 0 else None)
        if action != need:
            if action:
                raise TargetError(f"{where}: exit {code} with a {action} decision")
            raise TargetError(f"{where}: exit {code} without a {need} decision: {tail}")
        if code == 2 and event != "PreToolUse":
            raise TargetError(f"{where}: a hook cannot refuse a call already made")
        return code, answer
