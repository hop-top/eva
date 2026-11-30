# core/importers/ifsets.py
"""IFEval and IFBench_test as instruction-following cases for ``ifeval_check``.

Both sets share one row shape: ``key``, ``prompt``, ``instruction_id_list``
and ``kwargs`` (one object per instruction id, every possible key present
with ``null`` for the unused ones). Cases keep the non-null keys only.
"""
from __future__ import annotations

import importlib
from collections.abc import Iterator

from core.importers.base import Ctx, Source, meta, rows, slug

EXTRA_HINT = 'pip install "hop-top-eva[ifeval]"'


def _clean_value(v):
    # The Parquet copies type a column holding nulls as float64: 3 reads back as 3.0.
    return int(v) if isinstance(v, float) and v.is_integer() else v


def clean_kwargs(kwargs: list) -> list[dict]:
    return [{k: _clean_value(v) for k, v in (kw or {}).items() if v is not None}
            for kw in kwargs]


def ifsets_case(ctx: Ctx, source: Source, prefix: str, row: dict) -> dict | None:
    ids, kwargs = row.get("instruction_id_list"), row.get("kwargs")
    if not (isinstance(ids, list) and ids and isinstance(kwargs, list) and len(kwargs) == len(ids)
            and isinstance(row.get("prompt"), str)):
        return None
    return {
        "id": f"{prefix}-{slug(row['key'])}",
        "input": row["prompt"],
        "metadata": meta(ctx, source, f"train#{row['key']}",
                         instruction_id_list=list(ids), kwargs=clean_kwargs(kwargs)),
    }


def _registry() -> dict:
    """The vendored verifiers: needs the ``ifeval`` extra, not the nltk data."""
    try:
        registry = importlib.import_module("core.third_party.ifbench.instructions_registry")
    except ImportError as e:
        from core.importers import ImportRefused
        raise ImportRefused(
            f"checking instruction-following cases needs the 'ifeval' extra "
            f"({e.name} not installed): {EXTRA_HINT}") from e
    return registry.INSTRUCTION_DICT


def check_case(case: dict) -> str | None:
    """None when every instruction id is known and its verifier accepts the
    kwargs, built the way ``ifeval_check`` builds it; else why not."""
    registry = _registry()
    m = case["metadata"]
    for iid, kw in zip(m["instruction_id_list"], m["kwargs"]):
        if iid not in registry:
            return f"unknown instruction id {iid!r}"
        try:
            inst = registry[iid](iid)
            inst.build_description(**kw)
            args = inst.get_instruction_args()
            if args and "prompt" in args:
                inst.build_description(prompt=case["input"])
        except Exception as e:  # bad kwargs
            return f"{iid}: {type(e).__name__}: {e}"
    return None


def _stream(prefix: str):
    def stream(ctx: Ctx) -> Iterator[dict]:
        from core.importers.sources import SOURCES  # looked up per run, as the other sources do

        source = SOURCES[prefix]
        for _, row in rows(ctx, source.upstream, "default", "train", prefix):
            case = ifsets_case(ctx, source, prefix, row)
            if case and check_case(case) is None:
                yield case
    return stream


def _source(name: str, upstream: str, **kw) -> Source:
    return Source(name, upstream, "hf", "instruction-following", "ifeval_check",
                  _stream(name), **kw)


IFEVAL = _source("ifeval", "google/IFEval", licence="Apache-2.0", card_licence="apache-2.0")
IFBENCH = _source(
    "ifbench", "allenai/IFBench_test", licence=None,
    refusal="its dataset card carries no licence tag (the README text names ODC-BY-1.0 and "
            "third-party-model output terms); import it only after the licence is confirmed upstream")
