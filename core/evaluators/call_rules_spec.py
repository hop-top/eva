# core/evaluators/call_rules_spec.py
"""Parse ``metadata.call_rules`` into checks over a tool-call log.

One rule entry = one check (see ``call_rules`` for the rule kinds). A check is
``Check(id, facet, run)``; ``run(events)`` returns ``None`` when satisfied or
a plain-words violation. Calls are numbered from 1 in log order.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from core.events import ToolCallEvent
from core.evaluators.tool_call_match import ToolCallMatchEvaluator

KEYS = ("required", "forbidden", "allowed", "before", "max_calls", "last", "args", "counts",
        "any_of")
ARG_KEYS = {"tool", "arg", "contains", "one_of", "not_contains"}
COUNT_KEYS = {"tool", "min", "max"}

Events = list[ToolCallEvent]


class RulesError(ValueError):
    """The rules are malformed (reported as an ``error:`` score reason)."""


@dataclass
class Check:
    id: str
    facet: str
    run: Callable[[Events], "str | None | tuple[str | None, str]"]
    group_facet: str | None = None  # facet inside an any_of group, when not ``facet``


def _short(v: Any, limit: int = 60) -> str:
    t = repr(v)
    return t if len(t) <= limit else t[: limit - 3] + "..."


def _nums(events: Events, pred) -> list[int]:
    return [i for i, e in enumerate(events, 1) if pred(e)]


def _call_list(events: Events, nums: list[int]) -> str:
    return ", ".join(f"call {n} ({events[n - 1].tool_name})" for n in nums)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _str_list(block: dict, key: str, allow_empty: bool = True) -> list[str]:
    v = block[key]
    if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v) or (
        not allow_empty and not v
    ):
        raise RulesError(f"{key} must be a list of tool names (non-empty strings)")
    return v


def parse_rules(rules: Any) -> list[Check]:
    if not isinstance(rules, dict):
        raise RulesError("call_rules must be a mapping")
    unknown = [k for k in rules if k not in KEYS]
    if unknown:
        raise RulesError(f"unknown key {unknown[0]!r}; use {', '.join(KEYS)}")
    checks: list[Check] = []
    if "required" in rules:
        checks += [_required(n) for n in _str_list(rules, "required")]
    if "forbidden" in rules:
        checks += [_forbidden(n) for n in _str_list(rules, "forbidden")]
    if "allowed" in rules:
        checks.append(_allowed(set(_str_list(rules, "allowed"))))
    if "before" in rules:
        pairs = rules["before"]
        if not isinstance(pairs, list):
            raise RulesError("before must be a list of [first, ..., last] chains")
        for p in pairs:
            if not (isinstance(p, list) and len(p) >= 2
                    and all(isinstance(x, str) and x for x in p)):
                raise RulesError(f"before entry {_short(p)} must be two or more tool names")
            if p[-1] in p[:-1]:
                raise RulesError(
                    f"before entry {_short(p)}: the last tool may not appear earlier, "
                    "its first call could never satisfy the rule")
            checks.append(_before(*p))
    if "max_calls" in rules:
        n = rules["max_calls"]
        if not _is_int(n) or n < 0:
            raise RulesError("max_calls must be an integer >= 0")
        checks.append(_max_calls(n))
    if "last" in rules:
        if not isinstance(rules["last"], str) or not rules["last"]:
            raise RulesError("last must be a tool name")
        checks.append(_last(rules["last"]))
    for i, entry in enumerate(_entries(rules, "args"), 1):
        checks.append(_args(i, entry))
    for i, entry in enumerate(_entries(rules, "counts"), 1):
        checks.append(_counts(i, entry))
    if "any_of" in rules:
        groups = rules["any_of"]
        if not isinstance(groups, list) or not groups:
            raise RulesError("any_of must be a list of groups")
        checks += [_any_of(i, g) for i, g in enumerate(groups, 1)]
    if not checks:
        raise RulesError("call_rules has no checks (add required, forbidden, allowed, ...)")
    return checks


def _entries(rules: dict, key: str) -> list[dict]:
    if key not in rules:
        return []
    v = rules[key]
    if not isinstance(v, list) or not all(isinstance(e, dict) for e in v):
        raise RulesError(f"{key} must be a list of mappings")
    return v


# -- name rules ----------------------------------------------------------------

def _required(name: str) -> Check:
    def run(ev: Events):
        if not _nums(ev, lambda e: e.tool_name == name):
            return f"required tool {name!r} was never called"
    return Check(f"required:{name}", "completeness", run)


def _forbidden(name: str) -> Check:
    def run(ev: Events):
        hits = _nums(ev, lambda e: e.tool_name == name)
        if hits:
            return f"forbidden tool {name!r} called ({', '.join(f'call {n}' for n in hits)})"
    return Check(f"forbidden:{name}", "guards", run)


def _allowed(names: set[str]) -> Check:
    def run(ev: Events):
        out = _nums(ev, lambda e: e.tool_name not in names)
        if out:
            shown = ", ".join(sorted(names)) or "nothing"
            return f"call outside the allowed tools ({shown}): {_call_list(ev, out)}"
    return Check("allowed", "selection", run)


def _before(*chain: str) -> Check:
    """Every call to the last tool comes after the others, called in that order."""
    *firsts, last = chain

    def run(ev: Events):
        done = 0  # how many of ``firsts`` have been matched so far
        bad = []
        for n, e in enumerate(ev, 1):
            if e.tool_name == last and done < len(firsts):
                bad.append(n)
            if done < len(firsts) and e.tool_name == firsts[done]:
                done += 1
        if bad:
            want = (f"any call to {firsts[0]!r}" if len(firsts) == 1
                    else ", then ".join(repr(f) for f in firsts))
            return f"{_call_list(ev, bad)} came before {want}"
    return Check("before:" + ">".join(chain), "order", run)


def _max_calls(limit: int) -> Check:
    def run(ev: Events):
        if len(ev) > limit:
            return f"{len(ev)} calls, budget is {limit}"
    return Check("max_calls", "efficiency", run)


def _last(name: str) -> Check:
    def run(ev: Events):
        if not ev:
            return f"expected the last call to be {name!r}, but no call was made"
        if ev[-1].tool_name != name:
            return f"last call is {ev[-1].tool_name!r} (call {len(ev)}), expected {name!r}"
    return Check("last", "order", run)


# -- counts --------------------------------------------------------------------

def _counts(i: int, entry: dict) -> Check:
    unknown = [k for k in entry if k not in COUNT_KEYS]
    if unknown:
        raise RulesError(f"counts entry {i}: unknown key {unknown[0]!r}")
    tool = entry.get("tool")
    if not isinstance(tool, str) or not tool:
        raise RulesError(f"counts entry {i}: tool must be a tool name")
    lo, hi = entry.get("min"), entry.get("max")
    if lo is None and hi is None:
        raise RulesError(f"counts entry {i} ({tool}): give min and/or max")
    for key, v in (("min", lo), ("max", hi)):
        if key in entry and (not _is_int(v) or v < 0):
            raise RulesError(f"counts entry {i} ({tool}): {key} must be an integer >= 0")
    if lo is not None and hi is not None and lo > hi:
        raise RulesError(f"counts entry {i} ({tool}): min {lo} is above max {hi}")

    def run(ev: Events):
        n = len(_nums(ev, lambda e: e.tool_name == tool))
        if lo is not None and n < lo:
            return "completeness", f"{tool!r} called {n} time(s), at least {lo} required"
        if hi is not None and n > hi:
            return "efficiency", f"{tool!r} called {n} time(s), at most {hi} allowed"
    return Check(f"counts:{tool}", "completeness", run,
                 group_facet="efficiency" if lo is None else None)


# -- args ----------------------------------------------------------------------

def _args(i: int, entry: dict) -> Check:
    unknown = [k for k in entry if k not in ARG_KEYS]
    if unknown:
        raise RulesError(f"args entry {i}: unknown key {unknown[0]!r}")
    tool, arg = entry.get("tool"), entry.get("arg")
    if not isinstance(tool, str) or not tool:
        raise RulesError(f"args entry {i}: tool must be a tool name")
    if not isinstance(arg, str) or not arg:
        raise RulesError(f"args entry {i} ({tool}): arg must be an argument name")
    kinds = [k for k in ("contains", "one_of", "not_contains") if k in entry]
    if not kinds:
        raise RulesError(f"args entry {i} ({tool}.{arg}): give contains, one_of or not_contains")
    for k in kinds:
        v = entry[k]
        ok = isinstance(v, list) and v and (
            k == "one_of" or all(isinstance(x, str) and x for x in v))
        if not ok:
            what = "values" if k == "one_of" else "strings"
            raise RulesError(f"args entry {i} ({tool}.{arg}): {k} must be a non-empty list of {what}")
    matcher = ToolCallMatchEvaluator()

    def run(ev: Events):
        nums = _nums(ev, lambda e: e.tool_name == tool)
        problems: list[str] = []
        vals = [(n, (ev[n - 1].args or {}).get(arg)) for n in nums]
        if "contains" in kinds:
            need = [s.casefold() for s in entry["contains"]]
            if not any(isinstance(v, str) and all(s in v.casefold() for s in need)
                       for _, v in vals):
                where = f"; got {', '.join(f'call {n}: {_short(v)}' for n, v in vals)}" if vals else ""
                problems.append(
                    f"no call to {tool!r} has {arg!r} containing "
                    f"{', '.join(repr(s) for s in entry['contains'])}"
                    + ("" if vals else " (no call to it)") + where)
        if "one_of" in kinds:
            if not any(arg in (ev[n - 1].args or {}) and any(
                    matcher._equal(v, w) for w in entry["one_of"]) for n, v in vals):
                got = f"; got {', '.join(f'call {n}: {_short(v)}' for n, v in vals)}" if vals else ""
                problems.append(
                    f"no call to {tool!r} has {arg!r} equal to one of "
                    f"{_short(entry['one_of'], 120)}"
                    + ("" if vals else " (no call to it)") + got)
        if "not_contains" in kinds:
            bad = [str(s) for s in entry["not_contains"]]
            for n, v in vals:
                hit = [s for s in bad if isinstance(v, str) and s.casefold() in v.casefold()]
                if hit:
                    problems.append(
                        f"call {n} ({tool}): {arg!r} contains "
                        f"{', '.join(repr(s) for s in hit)}")
        return "; ".join(problems) or None
    return Check(f"args:{tool}.{arg}", "data_flow", run)


# -- any_of --------------------------------------------------------------------

def _any_of(i: int, group: Any) -> Check:
    if not isinstance(group, list) or len(group) < 2:
        raise RulesError(f"any_of group {i} must be a list of two or more rule mappings")
    alternatives: list[list[Check]] = []
    for j, rules in enumerate(group, 1):
        try:
            if isinstance(rules, dict) and "any_of" in rules:
                raise RulesError("any_of cannot be nested")
            alternatives.append(parse_rules(rules))
        except RulesError as e:
            raise RulesError(f"any_of group {i}, alternative {j}: {e}") from None

    def run(ev: Events):
        failed = []
        for j, checks in enumerate(alternatives, 1):
            outs = [c.run(ev) for c in checks]
            details = [o[1] if isinstance(o, tuple) else o for o in outs if o is not None]
            if not details:
                return None
            failed.append(f"({j}) {', '.join(details)}")
        return f"no alternative of any_of group {i} holds: {' '.join(failed)}"

    shared = {c.group_facet or c.facet for checks in alternatives for c in checks}
    return Check(f"any_of:{i}", shared.pop() if len(shared) == 1 else "completeness", run)
