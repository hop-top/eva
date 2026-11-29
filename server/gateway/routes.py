# server/gateway/routes.py — FastAPI router for /v1/proxy and /v1/contract/invoke
from __future__ import annotations
import json
import random
import uuid
from datetime import datetime, timezone
from typing import Any
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError, model_validator
from core.evaluators.builtin import BUILTIN_EVALUATOR_FACTORIES
from core.evaluators.errors import EvaluatorConfigError, JudgeAdapterRequired, build_evaluator
from core.evaluators.judge_support import (
    JUDGE_MULTI_TURN,
    NO_JUDGE_REASON,
    build_judge,
    judge_skip_reason,
)
from core.evaluators.prose_assertion import ProseAssertionEvaluator
from core.costing import estimate_cost, provider_of
from core.events import EventSink, NullEventSink
from core.models import (
    Artifact, Contract, EvaluatorResult, Invocation,
    RetryPolicy, EvaluatorRef, Turn, UsageRecord,
)
from server.gateway.proxy import forward_request, ProxyError
from server.gateway.evaluator import JudgeJob
from server.gateway.retry import retry_with_hint, RetryExhausted
from server.gateway.evaluate import EvaluateRequest, evaluate_output

def _capture_usage(
    response_data: Any,
    invocation_id: str,
    scope: str,
    target: str,
) -> None:
    """Extract usage from response_data (if present) and persist to _storage."""
    if _storage is None:
        return
    usage_dict: dict = {}
    if isinstance(response_data, dict):
        usage_dict = response_data.get("usage") or {}
    if not usage_dict:
        return
    reply_model = response_data.get("model")
    reply_model = reply_model if isinstance(reply_model, str) and reply_model else None
    model = reply_model or target
    provider = provider_of(None, reply_model)
    prompt_tokens = usage_dict.get("prompt_tokens")
    completion_tokens = usage_dict.get("completion_tokens")
    total_tokens = usage_dict.get("total_tokens")
    cost = estimate_cost(
        provider=None,
        model=reply_model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )
    usage_record = UsageRecord(
        usage_id=str(uuid.uuid4()),
        invocation_id=invocation_id,
        scope=scope,
        provider=provider,
        model=model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        estimated_cost_usd=cost,
        raw_usage_json=json.dumps(usage_dict),
    )
    _storage.save_usage_record(usage_record)


def _persist_judge_usage(records: list[UsageRecord], invocation_id: str) -> None:
    """Persist evaluator_judge usage records linked to invocation_id."""
    if _storage is None:
        return
    for record in records:
        _storage.save_usage_record(
            record.model_copy(update={"invocation_id": invocation_id})
        )


router = APIRouter(prefix="/v1")

_registry = None
_storage = None
_judge_adapter = None  # one judge per process; None = judge evaluators skip
_sample_rate: float = 1.0  # fraction of requests for which artifact writes occur


def _bind_versions() -> None:
    """Have the registry record contract versions in the gateway's storage."""
    if hasattr(_registry, "bind_storage"):
        _registry.bind_storage(_storage)


def set_registry(registry) -> None:
    global _registry
    if hasattr(_registry, "bind_storage") and _registry is not registry:
        _registry.bind_storage(None)
    _registry = registry
    _bind_versions()


def set_storage(storage) -> None:
    """Wire a SqliteStorage (or any compatible) instance for invocation persistence."""
    global _storage
    _storage = storage
    _bind_versions()


def set_judge_adapter(adapter) -> None:
    """Wire the process-wide judge adapter (None = no judge configured)."""
    global _judge_adapter
    _judge_adapter = adapter


def set_sample_rate(rate: float) -> None:
    """Set the observability sample rate (0.0-1.0). Called once at app startup."""
    global _sample_rate
    _sample_rate = max(0.0, min(1.0, rate))


def _is_sampled() -> bool:
    """Return True when this request should have full artifact writes."""
    return random.random() < _sample_rate


# Built-in evaluator factories live in core.evaluators.builtin (see imports
# above). Both the gateway and the standalone `eva run --contract` CLI
# dispatch through that registry, so a new evaluator added there shows up
# in both invocation paths automatically.
_BUILTIN_EVALUATOR_FACTORIES = BUILTIN_EVALUATOR_FACTORIES


class EvaluatorSpec(BaseModel):
    name: str
    mode: str = "binary"
    min_score: float = 1.0
    config: dict = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _own_mode_values(cls, data):
        if isinstance(data, dict):
            from core.evaluators.own_mode import check_pass_mode

            check_pass_mode(data.get("name"), data.get("mode"))
        return data

    @model_validator(mode="after")
    def _default_pass_rule(self) -> "EvaluatorSpec":
        # Same hook as core.models.EvaluatorRef: only unset mode/min_score.
        from core.evaluators.pass_rules import resolve_pass_rule

        sent = self.model_fields_set
        resolved = resolve_pass_rule(
            self.name,
            self.config,
            self.mode if "mode" in sent else None,
            self.min_score if "min_score" in sent else None,
        )
        if resolved is not None and resolved != (self.mode, self.min_score):
            self.mode, self.min_score = resolved
        return self


class ProxyRequest(BaseModel):
    target: str
    body: dict = Field(default_factory=dict)
    evaluators: list[EvaluatorSpec] = Field(default_factory=list)
    max_retries: int = 0
    hint: str | None = None
    backoff_ms: int = 0
    prompt_field: str | None = None
    history_field: str | None = None
    persona: str | None = None


def _build_evaluator_map(specs: list[EvaluatorSpec]) -> dict:
    """Sync-only evaluator map (queue tasks): no judge, no skipping.

    Judge factories raise JudgeAdapterRequired here (see
    core/evaluators/builtin.py:_require_llm); a bad config raises
    EvaluatorConfigError. Request handling uses
    `_build_request_evaluators`, which runs or skips them.
    """
    evaluator_map = {}
    for spec in specs:
        factory = _BUILTIN_EVALUATOR_FACTORIES.get(spec.name)
        if factory:
            evaluator_map[spec.name] = build_evaluator(
                spec.name, factory, spec.config, None
            )
    return evaluator_map


NO_PROMPT_FIELD_REASON = "judge evaluators need the request prompt: set prompt_field"
NO_HISTORY_FIELD_REASON = "needs conversation history: set history_field"
_RUNNER = "the gateway"


def _prompt_skip(prompt_field: str | None, body: dict) -> tuple[str | None, str | None]:
    """``(prompt, None)`` or ``(None, skip reason)`` for judge evaluators."""
    if not prompt_field:
        return None, NO_PROMPT_FIELD_REASON
    if prompt_field not in body:
        return None, f"request body has no field '{prompt_field}'"
    value = body[prompt_field]
    if not isinstance(value, str):
        return None, f"request body field '{prompt_field}' is not a string"
    return value, None


def _history_skip(
    history_field: str | None, body: dict
) -> tuple[list[dict[str, str]] | None, str | None]:
    """``(normalized_history, None)`` or ``(None, skip reason)`` for multi-turn judges."""
    if not history_field:
        return None, NO_HISTORY_FIELD_REASON
    if history_field not in body:
        return None, f"request body has no field '{history_field}'"
    value = body[history_field]
    if not isinstance(value, list):
        return None, f"request body field '{history_field}' is not a list"
    if not value:
        return None, f"request body field '{history_field}' is empty"
    normalized: list[dict[str, str]] = []
    for idx, item in enumerate(value):
        if not isinstance(item, dict):
            return (
                None,
                f"request body field '{history_field}' item {idx} is not an object",
            )
        try:
            turn = Turn.model_validate(item)
        except ValidationError:
            return (
                None,
                f"request body field '{history_field}' item {idx} is not a valid turn",
            )
        normalized.append({"role": turn.role, "content": turn.content})
    return normalized, None


def _last_user_prompt(conversation_history: list[dict[str, str]]) -> str | None:
    for turn in reversed(conversation_history):
        if turn.get("role") == "user" and turn.get("content"):
            return turn["content"]
    return None


def _build_request_evaluators(
    specs: list[EvaluatorSpec],
    prompt_field: str | None = None,
    body: dict | None = None,
    *,
    history_field: str | None = None,
    persona: str | None = None,
) -> tuple[dict, list[dict]]:
    """Build the evaluator map and the judge evaluators skipped for this request.

    Judge evaluators run when a judge is configured, they need nothing beyond
    (prompt, response) and ``body[prompt_field]`` is a string; multi-turn judge
    evaluators run when ``body[history_field]`` is a valid non-empty turn list;
    otherwise they are skipped with a reason, never an error. A bad evaluator
    config raises ``EvaluatorConfigError``.
    """
    body_dict = body or {}
    prompt, prompt_why = _prompt_skip(prompt_field, body_dict)
    conversation_history, history_why = _history_skip(history_field, body_dict)
    return build_evaluators_for_prompt(
        specs,
        prompt,
        prompt_why,
        conversation_history=conversation_history,
        history_why=history_why,
        persona=persona,
    )


def build_evaluators_for_prompt(
    specs: list[EvaluatorSpec],
    prompt: str | None,
    prompt_why: str | None,
    *,
    conversation_history: list[dict[str, str]] | None = None,
    history_why: str | None = None,
    persona: str | None = None,
) -> tuple[dict, list[dict]]:
    """`_build_request_evaluators` for a prompt already resolved by the caller.

    ``prompt_why`` is the skip reason for prompt-needing judges when ``prompt``
    is None. ``history_why`` is the skip reason for multi-turn judges when
    ``conversation_history`` is missing or invalid.
    """
    evaluator_map: dict = {}
    skipped: list[dict] = []
    has_history = bool(conversation_history)
    for spec in specs:
        factory = _BUILTIN_EVALUATOR_FACTORIES.get(spec.name)
        if not factory:
            continue
        try:
            ev = build_evaluator(spec.name, factory, spec.config, None)
        except JudgeAdapterRequired as exc:
            # Judge-based factories raise without an adapter (see
            # core/evaluators/builtin.py:_require_llm).
            err = exc
        else:
            if isinstance(ev, ProseAssertionEvaluator) and ev.needs_llm:
                if _judge_adapter is None:
                    skipped.append({"evaluator": spec.name, "reason": NO_JUDGE_REASON})
                else:
                    ev_with_adapter, why = build_judge(
                        factory, spec.config, _judge_adapter
                    )
                    if ev_with_adapter is not None:
                        evaluator_map[spec.name] = JudgeJob(
                            ev_with_adapter, prompt or ""
                        )
                    elif why is not None:
                        skipped.append({"evaluator": spec.name, "reason": why})
            else:
                evaluator_map[spec.name] = ev
            continue
        if spec.name in JUDGE_MULTI_TURN:
            why = judge_skip_reason(
                spec.name,
                spec.config,
                err,
                _judge_adapter,
                _RUNNER,
                has_history=has_history,
            )
            if not has_history and _judge_adapter is not None:
                why = history_why or "needs conversation history"
            if why is None and conversation_history:
                cfg = dict(spec.config)
                if spec.name == "role_adherence" and persona:
                    cfg["persona"] = persona
                ev, why = build_judge(factory, cfg, _judge_adapter)
                if ev is not None:
                    judge_prompt = (
                        prompt
                        if prompt is not None
                        else (_last_user_prompt(conversation_history) or "")
                    )
                    evaluator_map[spec.name] = JudgeJob(
                        ev,
                        judge_prompt,
                        context={"conversation_history": conversation_history},
                    )
            if why is not None:
                skipped.append({"evaluator": spec.name, "reason": why})
            continue
        why = judge_skip_reason(
            spec.name,
            spec.config,
            err,
            _judge_adapter,
            _RUNNER,
            has_history=has_history,
        )
        if why is None:
            why = prompt_why
        if why is None:
            ev, why = build_judge(factory, spec.config, _judge_adapter)
            if ev is not None:
                evaluator_map[spec.name] = JudgeJob(ev, prompt)
        if why is not None:
            skipped.append({"evaluator": spec.name, "reason": why})
    return evaluator_map, skipped


def contract_evaluator_specs(contract: Contract) -> list[EvaluatorSpec]:
    """Contract evaluator refs as specs.

    EvaluatorRef carries per-evaluator config (substring, pattern, schema, ...)
    as pydantic extras (see core.models.EvaluatorRef); forward them into
    EvaluatorSpec.config so factories receive the actual config.
    """
    return [
        EvaluatorSpec(
            name=ref.name,
            mode=ref.mode,
            min_score=ref.min_score,
            config=(ref.__pydantic_extra__ or {}),
        )
        for ref in contract.evaluators
    ]


def _persist_invocation(
    *,
    started_at: datetime,
    ended_at: datetime,
    request_body: dict,
    response_text: str | None,
    target: str,
    contract_name: str,
    request_id: str,
    trace_id: str | None,
    status: str,
    eval_results: list | None = None,
    run_id: str | None = None,
    event_sink: EventSink | NullEventSink | None = None,
    sampled: bool = True,
    source: str = "gateway_proxy",
    contract_version_id: str | None = None,
) -> str | None:
    """Build Artifact + Invocation + EvaluatorResult rows and persist via _storage.

    No-op (returns None) when _storage is None; otherwise returns the new
    invocation_id.

    When *sampled* is False the Invocation stub is still written (so counts remain
    accurate) but artifact writes and evaluator-result rows are skipped.

    Event contract for upstream agents:
      Upstream agents MUST emit tool calls via context["event_sink"].emit_tool_call(...)
      for every tool invocation they make.  Without emitted events, ToolCall rows will
      not be created and tool-level verification (audit, replay, drift) will be partial.
      The sink is provided in context["event_sink"]; it is always safe to call even
      when observability is disabled (NullEventSink is the default).
    """
    if _storage is None:
        return None

    duration_ms = int((ended_at - started_at).total_seconds() * 1000)

    # --- artifact writes (skipped when not sampled) ---
    req_artifact_id: str | None = None
    resp_artifact_id: str | None = None
    artifacts: list[Artifact] = []

    if sampled:
        req_artifact_id = str(uuid.uuid4())
        req_json = json.dumps(request_body)
        artifacts.append(Artifact(
            artifact_id=req_artifact_id,
            kind="request",
            content_type="application/json",
            storage_backend="inline",
            json_content=req_json,
            size_bytes=len(req_json.encode()),
            created_at=started_at,
        ))

        if response_text is not None:
            resp_artifact_id = str(uuid.uuid4())
            artifacts.append(Artifact(
                artifact_id=resp_artifact_id,
                kind="response",
                content_type="text/plain",
                storage_backend="inline",
                text_content=response_text,
                size_bytes=len(response_text.encode()),
                created_at=ended_at,
            ))

    invocation_id = str(uuid.uuid4())
    invocation = Invocation(
        invocation_id=invocation_id,
        run_id=run_id,
        source=source,  # type: ignore[arg-type]
        target=target,
        contract_name=contract_name,
        request_id=request_id,
        trace_id=trace_id,
        started_at=started_at,
        duration_ms=duration_ms,
        status=status,  # type: ignore[arg-type]
        request_artifact_id=req_artifact_id,
        response_artifact_id=resp_artifact_id,
        metadata_json=(
            json.dumps({"contract_version_id": contract_version_id})
            if contract_version_id else None
        ),
    )

    ev_results: list[EvaluatorResult] = []
    if sampled:
        for r in (eval_results or []):
            ev_results.append(EvaluatorResult(
                evaluator_result_id=str(uuid.uuid4()),
                invocation_id=invocation_id,
                evaluator=r.evaluator,
                mode=r.mode,
                min_score=r.min_score,
                score_value=r.score.value,
                passed=r.passed,
                reason=r.score.reason,
                duration_ms=r.duration_ms,
            ))

    _storage.save_invocation(invocation, ev_results, artifacts)

    # Drain event sink and persist ToolCall rows linked to this invocation (pass + fail paths)
    if sampled and event_sink is not None:
        tool_events = event_sink.drain()
        if tool_events:
            _storage.save_tool_calls(invocation_id, tool_events)
    return invocation_id


def _violation_response(
    eva_status: str,
    attempts: int,
    violations: list[dict],
    request_id: str,
    trace_id: str | None = None,
    skipped: list[dict] | None = None,
) -> JSONResponse:
    content: dict = {
        "eva_status": eva_status,
        "attempts": attempts,
        "violations": violations,
    }
    if skipped:
        content["skipped"] = skipped
    content["request_id"] = request_id
    content["trace_id"] = trace_id
    return JSONResponse(status_code=422, content=content)


def _pass_body(
    attempts: int,
    response: Any,
    request_id: str,
    trace_id: str | None,
    skipped: list[dict],
) -> dict:
    body: dict = {"eva_status": "pass", "attempts": attempts, "response": response}
    if skipped:
        body["skipped"] = skipped
    body["request_id"] = request_id
    body["trace_id"] = trace_id
    return body


@router.post("/proxy")
async def proxy(req: ProxyRequest) -> Any:
    from server.gateway.tracing import get_tracer, start_span
    tracer = get_tracer()
    request_id = str(uuid.uuid4())

    with start_span(
        tracer, "eva.proxy.request", {"target": req.target, "request_id": request_id}
    ) as span_ctx:
        trace_id = span_ctx.trace_id
        # event_sink injected so upstream agents can emit tool calls via
        #   context["event_sink"].emit_tool_call(tool_name, args, ...)
        sink = EventSink()
        context = {"request_id": request_id, "trace_id": trace_id, "event_sink": sink}
        try:
            evaluator_map, skipped = _build_request_evaluators(
                req.evaluators,
                req.prompt_field,
                req.body,
                history_field=req.history_field,
                persona=req.persona,
            )
        except EvaluatorConfigError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        contract = Contract(
            name="inline",
            provider=req.target,
            request_schema={},
            prompt_field=req.prompt_field,
            history_field=req.history_field,
            evaluators=[
                EvaluatorRef(name=s.name, mode=s.mode, min_score=s.min_score)
                for s in req.evaluators
            ],
            retry_policy=RetryPolicy(
                max_retries=req.max_retries,
                hint=req.hint,
                backoff_ms=req.backoff_ms,
            ),
        )

        async def call_agent(body: dict) -> str:
            proxy_resp = await forward_request(target=req.target, body=body, headers={})
            return proxy_resp.text

        sampled = _is_sampled()
        started_at = datetime.now(timezone.utc)
        retry_result = None
        exc_proxy: ProxyError | None = None
        exc_retry: RetryExhausted | None = None
        invocation_id: str | None = None

        try:
            retry_result = await retry_with_hint(
                agent_fn=call_agent,
                initial_body=req.body,
                contract=contract,
                evaluator_map=evaluator_map,
                context=context,
            )
        except ProxyError as exc:
            exc_proxy = exc
        except RetryExhausted as exc:
            exc_retry = exc
        finally:
            ended_at = datetime.now(timezone.utc)
            if exc_proxy is None:  # upstream_error path skips persistence (no response)
                _status = "pass" if retry_result is not None else "fail"
                _resp_text = (
                    retry_result.response_text if retry_result is not None
                    else (exc_retry.last_response if exc_retry else None)
                )
                _last = (
                    retry_result.eval_result if retry_result is not None
                    else (exc_retry.eval_result if exc_retry else None)
                )
                _eval_results = _last.results if _last else []
                invocation_id = _persist_invocation(
                    started_at=started_at,
                    ended_at=ended_at,
                    request_body=req.body,
                    response_text=_resp_text,
                    target=req.target,
                    contract_name="inline",
                    request_id=request_id,
                    trace_id=trace_id,
                    status=_status,
                    eval_results=_eval_results,
                    event_sink=sink,
                    sampled=sampled,
                )
                if invocation_id is not None and _last is not None:
                    _persist_judge_usage(_last.judge_usage, invocation_id)

        if exc_proxy is not None:
            raise HTTPException(status_code=502, detail=str(exc_proxy))
        if exc_retry is not None:
            return _violation_response(
                eva_status="contract_violation",
                attempts=exc_retry.attempts,
                violations=exc_retry.violations,
                request_id=request_id,
                trace_id=trace_id,
                skipped=skipped,
            )

        try:
            response_data = json.loads(retry_result.response_text)  # type: ignore[union-attr]
        except (json.JSONDecodeError, ValueError):
            response_data = retry_result.response_text  # type: ignore[union-attr]

        if invocation_id is not None:
            _capture_usage(response_data, invocation_id, "agent", req.target)
        return _pass_body(
            retry_result.attempts,  # type: ignore[union-attr]
            response_data,
            request_id,
            trace_id,
            skipped,
        )


class InvokeRequest(BaseModel):
    contract: str
    body: dict = Field(default_factory=dict)
    history_field: str | None = None
    persona: str | None = None


@router.post("/contract/invoke")
async def contract_invoke(req: InvokeRequest) -> Any:
    if _registry is None:
        raise HTTPException(status_code=503, detail="Contract registry not initialized")

    contract = _registry.get(req.contract)
    if contract is None:
        raise HTTPException(status_code=404, detail=f"Contract '{req.contract}' not found")
    # Taken with the contract itself, so a reload mid-request cannot split them.
    contract_version_id = (
        _registry.version_id(req.contract) if hasattr(_registry, "version_id") else None
    )

    from server.gateway.validation import validate_request_body, RequestValidationError
    from server.gateway.tracing import get_tracer, start_span
    tracer = get_tracer()
    request_id = str(uuid.uuid4())

    try:
        validate_request_body(req.body, contract.request_schema)
    except RequestValidationError as exc:
        return JSONResponse(
            status_code=400,
            content={
                "eva_status": "request_invalid",
                "violations": exc.violations,
                "contract": req.contract,
            },
        )

    with start_span(
        tracer, "eva.contract.invoke", {"contract": req.contract, "request_id": request_id}
    ) as span_ctx:
        trace_id = span_ctx.trace_id
        # event_sink injected so upstream agents can emit tool calls via
        #   context["event_sink"].emit_tool_call(tool_name, args, ...)
        invoke_sink = EventSink()
        context = {"request_id": request_id, "trace_id": trace_id, "event_sink": invoke_sink}
        history_field = (
            req.history_field if req.history_field is not None else contract.history_field
        )
        evaluator_map, skipped = _build_request_evaluators(
            contract_evaluator_specs(contract),
            contract.prompt_field,
            req.body,
            history_field=history_field,
            persona=req.persona,
        )

        async def call_agent(body: dict) -> str:
            proxy_resp = await forward_request(
                target=contract.provider, body=body, headers={}
            )
            return proxy_resp.text

        invoke_sampled = _is_sampled()
        invocation_id: str | None = None
        started_at = datetime.now(timezone.utc)
        retry_result = None
        exc_proxy: ProxyError | None = None
        exc_retry: RetryExhausted | None = None

        try:
            retry_result = await retry_with_hint(
                agent_fn=call_agent,
                initial_body=req.body,
                contract=contract,
                evaluator_map=evaluator_map,
                context=context,
            )
        except ProxyError as exc:
            exc_proxy = exc
        except RetryExhausted as exc:
            exc_retry = exc
        finally:
            ended_at = datetime.now(timezone.utc)
            if exc_proxy is None:
                _status = "pass" if retry_result is not None else "fail"
                _resp_text = (
                    retry_result.response_text if retry_result is not None
                    else (exc_retry.last_response if exc_retry else None)
                )
                _last = (
                    retry_result.eval_result if retry_result is not None
                    else (exc_retry.eval_result if exc_retry else None)
                )
                _eval_results = _last.results if _last else []
                invocation_id = _persist_invocation(
                    started_at=started_at,
                    ended_at=ended_at,
                    request_body=req.body,
                    response_text=_resp_text,
                    target=contract.provider,
                    contract_name=req.contract,
                    request_id=request_id,
                    trace_id=trace_id,
                    status=_status,
                    eval_results=_eval_results,
                    event_sink=invoke_sink,
                    sampled=invoke_sampled,
                    source="contract_invoke",
                    contract_version_id=contract_version_id,
                )
                if invocation_id is not None and _last is not None:
                    _persist_judge_usage(_last.judge_usage, invocation_id)

        if exc_proxy is not None:
            raise HTTPException(status_code=502, detail=str(exc_proxy))
        if exc_retry is not None:
            return _violation_response(
                eva_status="contract_violation",
                attempts=exc_retry.attempts,
                violations=exc_retry.violations,
                request_id=request_id,
                trace_id=trace_id,
                skipped=skipped,
            )

        try:
            response_data = json.loads(retry_result.response_text)  # type: ignore[union-attr]
        except (json.JSONDecodeError, ValueError):
            response_data = retry_result.response_text  # type: ignore[union-attr]

        if invocation_id is not None:
            _capture_usage(response_data, invocation_id, "agent", contract.provider)
        return _pass_body(
            retry_result.attempts,  # type: ignore[union-attr]
            response_data,
            request_id,
            trace_id,
            skipped,
        )


@router.post("/contract/evaluate")
async def contract_evaluate(req: EvaluateRequest) -> Any:
    return await evaluate_output(
        req,
        _registry,
        contract_evaluator_specs,
        build_evaluators_for_prompt,
    )
