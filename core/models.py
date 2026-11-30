# core/models.py
from __future__ import annotations
from datetime import datetime
from typing import Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.categories import CaseOutcome, CategoryScore, SinceScore
from core.preflight import GATE_RUN_FIELDS, PreflightTable


class Score(BaseModel):
    value: float
    reason: str | None = None
    metadata: dict = {}


class EvaluatorRef(BaseModel):
    # Per-evaluator config (substring, pattern, schema, …) flows through as
    # extras so gateway + CLI share one source of truth (T-0260).
    model_config = ConfigDict(extra="allow")

    name: str
    mode: Literal["binary", "threshold", "warn"] = "binary"
    min_score: float = 1.0

    @model_validator(mode="before")
    @classmethod
    def _own_mode_values(cls, data):
        # ``mode`` is only the pass mode (see core.evaluators.own_mode).
        if isinstance(data, dict):
            from core.evaluators.own_mode import check_pass_mode

            check_pass_mode(data.get("name"), data.get("mode"))
        return data

    @model_validator(mode="after")
    def _default_pass_rule(self) -> "EvaluatorRef":
        # An evaluator may derive mode/min_score from its config (e.g.
        # key_facts' threshold). Only what the user left unset is filled in.
        from core.evaluators.pass_rules import resolve_pass_rule

        sent = self.model_fields_set
        resolved = resolve_pass_rule(
            self.name,
            self.__pydantic_extra__ or {},
            self.mode if "mode" in sent else None,
            self.min_score if "min_score" in sent else None,
        )
        if resolved is not None and resolved != (self.mode, self.min_score):
            self.mode, self.min_score = resolved
        return self


class RetryPolicy(BaseModel):
    max_retries: int = 2
    hint: str | None = None
    backoff_ms: int = 0


class Contract(BaseModel):
    name: str
    provider: str
    consumer: str | None = None
    request_schema: dict = {}
    evaluators: list[EvaluatorRef] = []
    retry_policy: RetryPolicy = RetryPolicy()
    # Top-level request-body key holding the prompt for LLM-judge evaluators.
    prompt_field: str | None = None
    # Top-level request-body key holding conversation messages for multi-turn judges.
    history_field: str | None = None


class Result(BaseModel):
    test_id: str
    evaluator: str
    score: Score
    mode: Literal["binary", "threshold", "warn"]
    min_score: float = 1.0
    passed: bool = False
    duration_ms: int
    trace_id: str | None = None
    attempt_index: int = 0
    turn_index: int | None = None

    @model_validator(mode="after")
    def compute_passed(self) -> "Result":
        # NOTE: keep in sync with cli/run_contract.py::_passed
        # (standalone CLI duplicates this logic to avoid the
        # eva[server] extras dep). If you change either, update both.
        if (self.score.metadata or {}).get("applicable") is False:
            self.passed = True
            return self
        if self.mode == "binary":
            self.passed = self.score.value == 1.0
        elif self.mode == "threshold":
            self.passed = self.score.value >= self.min_score
        elif self.mode == "warn":
            self.passed = True
        return self


class Run(BaseModel):
    run_id: str
    dataset: str
    target: str
    results: list[Result] = []
    started_at: datetime
    duration_ms: int = 0
    passed: bool = False
    # Evaluator refs that could not run (e.g. judge-based evaluators with no
    # LLM adapter configured), as "name: reason" strings. Skips never fail a
    # run; they are surfaced so CI can notice silently-missing coverage.
    skipped: list[str] = []
    # One outcome per case (incl. cases no evaluator applied to) and the
    # per-category pass counts over scored cases; see core/categories.py.
    cases: list[CaseOutcome] = []
    categories: dict[str, CategoryScore] = {}
    # Set by `eva run --since`: accuracy on cases added since a date.
    since: SinceScore | None = None
    repeat: int = 1
    k: int = 1
    pass_at_1: float | None = None
    pass_at_k: float | None = None
    pass_pow_k: float | None = None
    # Preflight gate (datasets with a ``preflight:`` block); see core/preflight.py.
    # ``stopped_early`` runs hold a partial score: cases not run have no result.
    stopped_early: bool = False
    stop_reason: str | None = None
    skipped_categories: list[str] = []
    not_run: int = 0
    not_run_by_category: dict[str, int] = {}
    preflight: PreflightTable | None = None

    def to_json(self) -> str:
        """JSON of the run; the gate fields appear only when a gate was active."""
        exclude = GATE_RUN_FIELDS if self.preflight is None else None
        return self.model_dump_json(exclude=exclude)


# ---------------------------------------------------------------------------
# Observability models (P1)
# ---------------------------------------------------------------------------

ArtifactKind = Literal[
    "request", "response", "retrieval", "tool_args", "tool_result",
    "reasoning", "contract", "transcript",
]
StorageBackend = Literal["inline", "sqlite_blob", "file"]
InvocationSource = Literal["offline_run", "gateway_proxy", "contract_invoke"]
InvocationStatus = Literal["pass", "fail", "upstream_error", "request_invalid"]


class Artifact(BaseModel):
    artifact_id: str  # UUID as str
    kind: ArtifactKind
    content_type: str
    storage_backend: StorageBackend
    text_content: Optional[str] = None
    json_content: Optional[str] = None
    blob_path: Optional[str] = None
    sha256: Optional[str] = None
    size_bytes: Optional[int] = None
    mime_type: Optional[str] = None
    redacted: bool = False
    created_at: datetime


class Invocation(BaseModel):
    invocation_id: str  # UUID as str
    run_id: Optional[str] = None  # FK to Run
    source: InvocationSource
    dataset: Optional[str] = None
    test_id: Optional[str] = None
    target: str
    provider: Optional[str] = None
    model: Optional[str] = None
    model_version: Optional[str] = None
    contract_name: Optional[str] = None
    request_id: Optional[str] = None
    trace_id: Optional[str] = None
    started_at: datetime
    duration_ms: Optional[int] = None
    status: InvocationStatus
    request_artifact_id: Optional[str] = None   # FK to Artifact
    response_artifact_id: Optional[str] = None  # FK to Artifact
    retrieval_artifact_id: Optional[str] = None # FK to Artifact
    transcript_artifact_id: Optional[str] = None  # FK to Artifact
    metadata_json: Optional[str] = None
    attempt_index: int = 0


class EvaluatorResult(BaseModel):
    evaluator_result_id: str  # UUID as str
    invocation_id: str        # FK to Invocation
    evaluator: str
    mode: Optional[str] = None
    min_score: Optional[float] = None
    score_value: Optional[float] = None
    passed: Optional[bool] = None
    reason: Optional[str] = None
    duration_ms: Optional[int] = None
    metadata_json: Optional[str] = None
    turn_index: Optional[int] = None


class ToolCall(BaseModel):
    tool_call_id: str          # UUID as str
    invocation_id: str         # FK to Invocation
    step_index: int
    tool_name: str
    args_artifact_id: Optional[str] = None    # FK to Artifact
    result_artifact_id: Optional[str] = None  # FK to Artifact
    error_text: Optional[str] = None
    started_at: datetime
    duration_ms: Optional[int] = None
    status: str  # "success" | "error"
    trace_id: Optional[str] = None
    span_id: Optional[str] = None
    metadata_json: Optional[str] = None
    # Original argument string when the call's arguments were not valid JSON
    # (read from metadata_json); None otherwise.
    raw_args: Optional[str] = None
    turn_index: Optional[int] = None


class UsageRecord(BaseModel):
    usage_id: str              # UUID as str
    invocation_id: str         # FK to Invocation
    scope: str                 # "agent" | "evaluator_judge" | "user_simulator" | "tool"
    provider: Optional[str] = None
    model: str
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    estimated_cost_usd: Optional[float] = None
    latency_ms: Optional[int] = None
    raw_usage_json: Optional[str] = None


class Annotation(BaseModel):
    annotation_id: str                          # UUID as str
    invocation_id: str                          # FK to Invocation
    reviewer: str
    label: Optional[str] = None
    score: Optional[float] = None
    notes: Optional[str] = None
    corrected_output_artifact_id: Optional[str] = None  # FK to Artifact
    created_at: datetime
    metadata_json: Optional[str] = None


class DatasetVersion(BaseModel):
    dataset_version_id: str    # UUID as str
    dataset: str
    dataset_hash: str
    git_sha: Optional[str] = None
    source_path: str
    created_at: datetime


class ContractVersion(BaseModel):
    contract_version_id: str   # UUID as str
    contract_name: str
    contract_hash: str
    git_sha: Optional[str] = None
    artifact_id: Optional[str] = None  # FK to Artifact
    created_at: datetime


# ---------------------------------------------------------------------------
# Multi-turn conversation models
# ---------------------------------------------------------------------------

class Turn(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str


class ConversationTestCase(BaseModel):
    id: str
    turns: list[Turn] = []
    expected_output: str | None = None
    retrieval_context: str | None = None
    tools: list[dict] | None = None
    tool_choice: str | dict | None = None
    expected_tools: list[str] | None = None
    expected_args: dict[str, dict] | None = None
    persona: str | None = None
    goal: str | None = None
    max_turns: int = Field(default=8, ge=1)
    supersedes: str | None = None
    metadata: dict = {}

    @model_validator(mode="before")
    @classmethod
    def _no_tool_replies(cls, data):
        if isinstance(data, dict) and "tool_replies" in data:
            raise ValueError(
                "tool_replies is not supported in conversation cases; "
                "use a flat dataset case"
            )
        return data

    @model_validator(mode="after")
    def _tool_choice_needs_tools(self) -> "ConversationTestCase":
        if self.tool_choice is not None and not self.tools:
            raise ValueError("tool_choice requires tools")
        return self
