# core/importers/bfcl.py
"""Berkeley Function Calling Leaderboard (V4, single turn) as tool-calling cases.

Rows come from the ``ShishirPatil/gorilla`` repository
(``berkeley-function-call-leaderboard/bfcl_eval/data``): JSON-lines question
files ``BFCL_v4_<group>.json`` (``id``, ``question`` = list of turns, each a
list of ``{role, content}`` messages, ``function`` = list of schemas) and, for
the four groups with expected calls, ``possible_answer/BFCL_v4_<group>.json``
(``id``, ``ground_truth`` = ``[{function: {argument: [accepted values]}}]``).
That answer format is what ``tool_call_match`` reads as ``expected_calls``.
"""
from __future__ import annotations

import copy
import re
from collections.abc import Iterator

from core.events import ToolCallEvent
from core.evaluators.tool_call_match import ToolCallMatchEvaluator
from core.importers.base import Ctx, Source, meta, round_robin, slug

DATA = "berkeley-function-call-leaderboard/bfcl_eval/data"
CALL_GROUPS = ("simple_python", "multiple", "parallel_multiple", "live_multiple")
NONE_GROUPS = ("irrelevance", "live_irrelevance")
NAME_OK = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

# bfcl_eval/constants/type_mappings.py, GORILLA_TO_OPENAPI: BFCL's own map
# from its schema types to the OpenAI-compatible ones.
GORILLA_TO_OPENAPI = {
    "integer": "integer", "number": "number", "float": "number", "string": "string",
    "boolean": "boolean", "bool": "boolean", "array": "array", "list": "array",
    "dict": "object", "object": "object", "tuple": "array", "any": "string",
    "byte": "integer", "short": "integer", "long": "integer", "double": "number",
    "char": "string", "ArrayList": "array", "Array": "array", "HashMap": "object",
    "Hashtable": "object", "Queue": "array", "Stack": "array", "Any": "string",
    "String": "string", "Bigint": "integer",
}


def _openapi_type(t) -> str:
    return GORILLA_TO_OPENAPI.get(t, "string") if isinstance(t, str) else "string"


def _cast_items(items: dict) -> None:
    """Item schemas: type mapped, no float format (as BFCL does)."""
    items["type"] = _openapi_type(items.get("type"))
    if items["type"] == "array" and isinstance(items.get("items"), dict):
        _cast_items(items["items"])
    elif items["type"] == "object" and isinstance(items.get("properties"), dict):
        _cast_properties(items["properties"])


def _cast_properties(props: dict) -> None:
    """Port of ``_cast_to_openai_type`` in bfcl_eval/model_handler/utils.py.

    A property without a type, or with one outside the map, becomes a string;
    a float also gets ``format: float`` and a note in its description.
    """
    for schema in props.values():
        if not isinstance(schema, dict):
            continue
        if schema.get("type") == "float":
            schema["format"] = "float"
            schema["description"] = schema.get("description", "") + " This is a float type value."
        schema["type"] = _openapi_type(schema.get("type"))
        if schema["type"] in ("array", "object"):
            if isinstance(schema.get("properties"), dict):
                _cast_properties(schema["properties"])
            elif isinstance(schema.get("items"), dict):
                _cast_items(schema["items"])


def rewrite_name(name: str) -> str:
    """bfcl_eval/model_handler/utils.py ``convert_to_tool``: OpenAI-compatible
    models reject ``.`` in function names, BFCL replaces it with ``_``."""
    return name.replace(".", "_")


def openai_tools(functions: list) -> list[dict] | None:
    """Upstream function schemas as OpenAI tools; None when a name collides or is invalid."""
    tools, seen = [], set()
    for fn in copy.deepcopy(functions):
        name = rewrite_name(str(fn.get("name", "")))
        if not NAME_OK.match(name) or name in seen:
            return None
        seen.add(name)
        params = fn.get("parameters") or {}
        params["type"] = "object"
        params["properties"] = params.get("properties") or {}
        _cast_properties(params["properties"])
        tools.append({"type": "function", "function": {
            "name": name, "description": fn.get("description", ""), "parameters": params}})
    return tools


def single_user_message(row: dict) -> str | None:
    """The one user message of a one-turn row; None for anything else (eva
    cases carry a single ``input`` string, no system or multi-message form)."""
    q = row.get("question")
    if not (isinstance(q, list) and len(q) == 1 and isinstance(q[0], list) and len(q[0]) == 1):
        return None
    msg = q[0][0]
    if isinstance(msg, dict) and msg.get("role") == "user" and isinstance(msg.get("content"), str):
        return msg["content"]
    return None


def bfcl_case(ctx: Ctx, source: Source, group: str, row: dict,
              truth: list | None) -> tuple[dict | None, str]:
    """(case, why not): a case is None when the row cannot be represented."""
    text = single_user_message(row)
    if text is None:
        return None, "not a single user message in one turn"
    functions = row.get("function")
    if not isinstance(functions, list) or not functions:
        return None, "no function offered"
    tools = openai_tools(functions)
    if tools is None:
        return None, "function name invalid or colliding after rewrite"
    extra: dict = {"group": group}
    if group in CALL_GROUPS:
        if not truth or not all(isinstance(c, dict) and len(c) == 1 for c in truth):
            return None, "no usable ground truth"
        expected = [{rewrite_name(n): a for n, a in c.items()} for c in truth]
        extra["expected_calls"] = expected
        extra["call_match"] = "single" if len(expected) == 1 else "parallel"
    else:
        extra["call_match"] = "none"
    return {
        "id": f"bfcl-{slug(row['id'])}",
        "input": text,
        "tools": tools,
        "metadata": meta(ctx, source, f"{group}#{row['id']}", **extra),
    }, ""


def _plain(value):
    """A model-style argument from an accepted value. Nested objects in the
    possible_answer files list alternatives per key; take the first."""
    if isinstance(value, dict):
        return {k: _plain(v[0]) for k, v in value.items()
                if isinstance(v, list) and v and "" not in v}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def check_case(case: dict) -> str | None:
    """None when the case's own ground truth passes ``tool_call_match``
    (an empty log for ``none`` cases); else why not."""
    m = case["metadata"]
    mode = m["call_match"]
    props = {t["function"]["name"]: t["function"]["parameters"]["properties"]
             for t in case["tools"]}
    events = []
    for i, call in enumerate(m.get("expected_calls", [])):
        (name, accepted), = call.items()
        if name not in props:
            return f"expected call to {name!r}, not among the tools"
        stray = [a for a in accepted if a not in props[name]]
        if stray:
            return f"{name}: argument {stray[0]!r} not in the function schema"
        args = {a: _plain(v[0]) for a, v in accepted.items()
                if isinstance(v, list) and v and "" not in v}
        events.append(ToolCallEvent(tool_name=name, args=args, step_index=i))
    score = ToolCallMatchEvaluator().check(events, m.get("expected_calls", []), match=mode)
    return None if score.value == 1.0 else (score.reason or "ground truth fails")


def bfcl_stream(ctx: Ctx) -> Iterator[dict]:
    """Six groups in turn; each in seeded order, rows that fail the check dropped."""
    def one(group: str) -> Iterator[dict]:
        base = f"{DATA}/BFCL_v4_{group}.json"
        rows = ctx.fx.raw_jsonl(SOURCE.upstream, ctx.rev, base)
        truth = None
        if group in CALL_GROUPS:
            ans = ctx.fx.raw_jsonl(SOURCE.upstream, ctx.rev, f"{DATA}/possible_answer/BFCL_v4_{group}.json")
            truth = {a["id"]: a.get("ground_truth") for a in ans}
        for idx in ctx.order(len(rows), f"bfcl:{group}"):
            row = rows[idx]
            case, _ = bfcl_case(ctx, SOURCE, group, row, truth.get(row["id"]) if truth else None)
            if case and check_case(case) is None:
                yield case

    return round_robin([one(g) for g in (*CALL_GROUPS, *NONE_GROUPS)])


SOURCE = Source("bfcl", "ShishirPatil/gorilla", "git", "tool-calling", "tool_call_match",
                bfcl_stream, "Apache-2.0")
