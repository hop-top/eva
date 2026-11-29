# core/retention.py — explicit age-based pruning of the observability store.
"""Delete stored invocations, and what hangs off them, older than a TTL.

Nothing here runs implicitly: ``eva store prune`` is the only caller.

"Older" is measured on ``InvocationRecord.started_at`` and
``RunRecord.started_at`` (UTC) being before ``now - ttl_days``.

Deleted together with an old invocation: its evaluator results, tool calls,
usage records, annotations, and the artifacts only it references (request,
response, retrieval, tool args/results, reasoning, annotation corrections).
An artifact that a surviving row still references is kept. A run is deleted
when it is old and no surviving invocation belongs to it.

Never deleted: per-case results (``CaseResultRecord``), dataset and contract
version records, and the artifacts contract versions reference.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from sqlmodel import Session, col, delete, select

if TYPE_CHECKING:
    from core.storage import SqliteStorage

TABLES = (
    "invocations",
    "evaluator_results",
    "tool_calls",
    "usage_records",
    "annotations",
    "artifacts",
    "runs",
)


def _reasoning_id(metadata_json: str | None) -> str | None:
    if not metadata_json:
        return None
    try:
        meta = json.loads(metadata_json)
    except ValueError:
        return None
    rid = meta.get("reasoning_artifact_id") if isinstance(meta, dict) else None
    return rid if isinstance(rid, str) else None


def _chunks(ids: set[str], n: int = 500):
    items = sorted(ids)
    for i in range(0, len(items), n):
        yield items[i:i + n]


def prune_store(
    storage: "SqliteStorage",
    ttl_days: int,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Delete (or, with *dry_run*, count) rows older than *ttl_days*.

    Returns ``{"cutoff": iso-8601 UTC, "dry_run": bool, "counts": {table: n}}``
    with a count for every name in ``TABLES``. One transaction: a failure
    deletes nothing. Running it again deletes nothing more.
    """
    from core.storage import (
        AnnotationRecord, ArtifactRecord, ContractVersionRecord,
        EvaluatorResultRecord, InvocationRecord, RunRecord, ToolCallRecord,
        UsageRecordRecord,
    )

    if ttl_days <= 0:
        raise ValueError(f"ttl_days must be positive, got {ttl_days}")
    # Stored datetimes are UTC; compare with an aware UTC value.
    cutoff = (now or datetime.now(tz=timezone.utc)).astimezone(timezone.utc) - timedelta(
        days=ttl_days
    )
    cutoff_db = cutoff

    with Session(storage.engine) as s:
        old = select(InvocationRecord.invocation_id).where(
            InvocationRecord.started_at < cutoff_db
        )
        doomed = set(s.exec(old).all())

        def count(model, column) -> int:
            if not doomed:
                return 0
            return len(s.exec(select(column).where(col(model.invocation_id).in_(old))).all())

        counts = {
            "invocations": len(doomed),
            "evaluator_results": count(EvaluatorResultRecord, EvaluatorResultRecord.evaluator_result_id),
            "tool_calls": count(ToolCallRecord, ToolCallRecord.tool_call_id),
            "usage_records": count(UsageRecordRecord, UsageRecordRecord.usage_id),
            "annotations": count(AnnotationRecord, AnnotationRecord.annotation_id),
        }

        # Artifacts: referenced by doomed rows, and by no surviving row.
        def refs(inv_filter) -> set[str]:
            ids: set[str] = set()
            for inv in s.exec(select(InvocationRecord).where(inv_filter)).all():
                ids.update(
                    a for a in (inv.request_artifact_id, inv.response_artifact_id,
                                inv.retrieval_artifact_id, inv.transcript_artifact_id,
                                _reasoning_id(inv.metadata_json))
                    if a
                )
            for col_ in (ToolCallRecord.args_artifact_id, ToolCallRecord.result_artifact_id):
                ids.update(
                    a for a in s.exec(
                        select(col_).where(inv_filter_for(ToolCallRecord, inv_filter))
                    ).all() if a
                )
            ids.update(
                a for a in s.exec(
                    select(AnnotationRecord.corrected_output_artifact_id).where(
                        inv_filter_for(AnnotationRecord, inv_filter)
                    )
                ).all() if a
            )
            return ids

        def inv_filter_for(model, inv_filter):
            sub = select(InvocationRecord.invocation_id).where(inv_filter)
            return col(model.invocation_id).in_(sub)

        gone = refs(InvocationRecord.started_at < cutoff_db)
        kept = refs(InvocationRecord.started_at >= cutoff_db)
        kept.update(
            a for a in s.exec(select(ContractVersionRecord.artifact_id)).all() if a
        )
        art_ids = gone - kept
        counts["artifacts"] = sum(
            len(s.exec(select(ArtifactRecord.artifact_id).where(
                col(ArtifactRecord.artifact_id).in_(chunk)
            )).all())
            for chunk in _chunks(art_ids)
        )

        live_runs = select(InvocationRecord.run_id).where(
            InvocationRecord.started_at >= cutoff_db,
            col(InvocationRecord.run_id).is_not(None),
        )
        old_runs = select(RunRecord.run_id).where(
            RunRecord.started_at < cutoff_db,
            col(RunRecord.run_id).not_in(live_runs),
        )
        run_ids = set(s.exec(old_runs).all())
        counts["runs"] = len(run_ids)

        if not dry_run:
            if doomed:
                for model in (EvaluatorResultRecord, ToolCallRecord,
                              UsageRecordRecord, AnnotationRecord):
                    s.exec(delete(model).where(col(model.invocation_id).in_(old)))  # type: ignore[call-overload]
                s.exec(delete(InvocationRecord).where(col(InvocationRecord.invocation_id).in_(old)))  # type: ignore[call-overload]
            for chunk in _chunks(art_ids):
                s.exec(delete(ArtifactRecord).where(col(ArtifactRecord.artifact_id).in_(chunk)))  # type: ignore[call-overload]
            for chunk in _chunks(run_ids):
                s.exec(delete(RunRecord).where(col(RunRecord.run_id).in_(chunk)))  # type: ignore[call-overload]
            s.commit()

    return {"cutoff": cutoff.isoformat(), "dry_run": dry_run, "counts": counts}
