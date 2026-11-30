# core/importers/base.py
"""Shared pieces of the import sources: context, source record, ordering helpers."""
from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from core.importers.fetch import Fetcher, RowTruncated

@dataclass
class Ctx:
    fx: Fetcher
    seed: str
    today: str
    rev: str = ""           # upstream revision, filled in by the runner
    verify: Callable[[str, dict], bool] | None = None

    def order(self, total: int, key: str) -> list[int]:
        """Row indices in a seeded order that depends on nothing but the key."""
        tag = f"{key}:{self.seed}"
        return sorted(range(total), key=lambda i: hashlib.sha256(f"{tag}:{i}".encode()).digest())


@dataclass(frozen=True)
class Source:
    name: str
    upstream: str                 # dataset id / repo
    kind: str                     # hf | git
    category: str
    evaluator: str
    stream: Callable[[Ctx], Iterator[dict]] | None
    licence: str | None           # what cases are stamped with; None = refuse
    card_licence: str | None = None   # Hub card tag to re-check at import time
    refusal: str = ""


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-")


def round_robin(streams: list[Iterator[dict]]) -> Iterator[dict]:
    live = list(streams)
    while live:
        for it in list(live):
            try:
                yield next(it)
            except StopIteration:
                live.remove(it)


def meta(ctx: Ctx, source: Source, ref: str, **extra) -> dict:
    return {
        "category": source.category,
        "source": f"{source.upstream}:{ref}@{ctx.rev[:12]}",
        "licence": source.licence,
        "added": ctx.today,
        "origin": "import",
        **extra,
    }


def rows(ctx: Ctx, dataset: str, config: str, split: str, key: str) -> Iterator[tuple[int, dict]]:
    total = ctx.fx.total(dataset, config, split)
    for idx in ctx.order(total, key):
        try:
            yield idx, ctx.fx.row(dataset, config, split, idx)
        except RowTruncated:
            continue
