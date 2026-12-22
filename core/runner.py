# core/runner.py
import asyncio
from dataclasses import dataclass
import inspect
import json
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Awaitable

import pluggy

from core.categories import (
    CaseOutcome,
    case_labels,
    category_scores,
    pass_at_1,
    pass_at_k,
    pass_pow_k,
)
from core.chat_targets import ChatResult, TargetError
from core.adapters import CaseResultStore
from core.case_results import build_record
from core.costing import estimate_cost, provider_of, usage_from_reply
from core.dataset import ConversationDataset, Dataset, case_hash
from core.evaluators.errors import JudgeAdapterRequired, build_evaluator
from core.evaluators.judge_support import (
    JUDGE_PER_TURN,
    NO_JUDGE_REASON,
    UsageCollector,
    case_missing_input_reason,
    run_judge_with_usage,
)
from core.events import EventSink, NullEventSink
from core.llm import JudgeConfigError
from core.preflight import run_gated
from core.models import (
    Artifact, ConversationTestCase, EvaluatorResult, Invocation, Result, Run, Score, UsageRecord,
)
from core.user_simulator import DEFAULT_PERSONA, UserSimulator

try:
    from core.otel import NoopOtelAdapter
except ImportError:
    NoopOtelAdapter = None


def _make_noop_adapter():
    """Minimal no-op otel adapter when core.otel is absent."""

    class _NoopSpan:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def set_attribute(self, key: str, value: Any):
            pass

    class _Noop:
        def start_span(self, name: str, **attrs: Any):
            return _NoopSpan()

    return _Noop()


@dataclass
class _AttemptRecord:
    results: list[Result]
    outcome: CaseOutcome
    target_error: str | None
    chat: ChatResult | None


class Runner:
    def __init__(
        self,
        pm: pluggy.PluginManager,
        # May return plain text, or a ChatResult carrying reasoning, model,
        # usage and latency (chat targets). Raising TargetError records the
        # case as an upstream_error instead of aborting the run.
        call_agent: Callable[[str, str], Awaitable[str | ChatResult]],
        # concurrency accepts str mode or legacy int (backwards compat)
        concurrency: int | str = "semaphore",
        max_workers: int = 4,
        min_score: float = 0.0,
        otel_adapter: Any = None,
        storage: Any = None,
        event_sink: EventSink | NullEventSink | None = None,
        llm_adapter: Any = None,
        use_builtins: bool = True,
    ):
        self.pm = pm
        self.call_agent = call_agent
        self.min_score = min_score
        # Optional LLM adapter for judge-based builtin evaluators (see
        # core.llm.build_llm_adapter). None = judge refs skip with a reason.
        self.llm_adapter = llm_adapter
        # Resolve dataset.evaluators entries against the builtin factory
        # registry (core/evaluators/builtin.py) in addition to pluggy hooks.
        self.use_builtins = use_builtins
        self.storage = storage  # optional SqliteStorage; None = no persistence
        # NOTE: a single shared sink across concurrent invocations leaks tool
        # events between in-flight tests and lets one drain() clear another
        # test's buffer. The runner now allocates a fresh EventSink per
        # invocation inside run_one(); this attribute is retained only for
        # backwards-compat callers that read it directly. It is NOT consulted
        # during per-test evaluation or persistence.
        self.event_sink: EventSink | NullEventSink = event_sink or NullEventSink()

        # Backwards compat: old callers passed concurrency as plain int
        if isinstance(concurrency, int):
            self.concurrency_mode = "semaphore"
            self.max_workers = concurrency
        else:
            self.concurrency_mode = concurrency
            self.max_workers = max_workers

        if otel_adapter is not None:
            self.otel = otel_adapter
        elif NoopOtelAdapter is not None:
            self.otel = NoopOtelAdapter()
        else:
            self.otel = _make_noop_adapter()

    @staticmethod
    def _usage_record(
        invocation_id: str, chat: ChatResult | None, raw_response: Any
    ) -> UsageRecord | None:
        """Usage row for one target call, with its estimated cost.

        Chat targets always report usage; their provider and model price the
        call. URL targets get a row only when the reply is JSON carrying a
        ``usage`` object (model from the reply's ``model``, if any). Cost is
        None when the model is not in the pricing table.
        """
        if chat is not None:
            if chat.provider is None and not chat.usage:
                return None
            model = chat.model
            provider = chat.provider or provider_of(None, model)
            usage, latency_ms = chat.usage, chat.latency_ms
        else:
            found = (
                usage_from_reply(raw_response) if isinstance(raw_response, str) else None
            )
            if found is None:
                return None
            model, usage = found
            provider, latency_ms = provider_of(None, model), None
        return UsageRecord(
            usage_id=str(uuid.uuid4()),
            invocation_id=invocation_id,
            scope="agent",
            provider=provider,
            model=model or "unknown",
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            total_tokens=usage.get("total_tokens"),
            estimated_cost_usd=estimate_cost(
                provider,
                model,
                usage.get("prompt_tokens"),
                usage.get("completion_tokens"),
            ),
            latency_ms=latency_ms,
            raw_usage_json=json.dumps(usage),
        )

    @staticmethod
    def _validate_repeat_k(repeat: int, k: int | None) -> tuple[int, int]:
        if repeat < 1:
            raise ValueError(f"repeat must be at least 1, got {repeat}")
        k_val = repeat if k is None else k
        if k_val < 1:
            raise ValueError(f"k must be at least 1, got {k_val}")
        if k_val > repeat:
            raise ValueError(f"k ({k_val}) cannot exceed repeat ({repeat})")
        return repeat, k_val

    @staticmethod
    def _aggregate_repeat_outcomes(
        case_attempts: list[list[CaseOutcome]],
        k: int,
    ) -> tuple[list[CaseOutcome], float | None, float | None, float | None]:
        """Aggregate per-attempt CaseOutcomes into one CaseOutcome per case
        plus run-level arithmetic means for (pass@1, pass@k, pass^k).
        """
        cases: list[CaseOutcome] = []
        p1_vals: list[float] = []
        pk_vals: list[float] = []
        ppk_vals: list[float] = []

        for attempts in case_attempts:
            if not attempts:
                continue
            first = attempts[0]
            scored_attempts = [a for a in attempts if a.scored]
            n = len(scored_attempts)
            c = sum(1 for a in scored_attempts if a.passed)
            p1 = pass_at_1(n, c)
            pk = pass_at_k(n, c, k)
            ppk = pass_pow_k(n, c, k)
            outcome = CaseOutcome(
                test_id=first.test_id,
                category=first.category,
                added=first.added,
                scored=n > 0,
                passed=n > 0 and c == n,
                attempts=len(attempts),
                passed_attempts=c,
                pass_at_1=p1,
                pass_at_k=pk,
                pass_pow_k=ppk,
            )
            cases.append(outcome)
            if outcome.scored:
                if p1 is not None:
                    p1_vals.append(p1)
                if pk is not None:
                    pk_vals.append(pk)
                if ppk is not None:
                    ppk_vals.append(ppk)

        mean_p1 = sum(p1_vals) / len(p1_vals) if p1_vals else None
        mean_pk = sum(pk_vals) / len(pk_vals) if pk_vals else None
        mean_ppk = sum(ppk_vals) / len(ppk_vals) if ppk_vals else None
        return cases, mean_p1, mean_pk, mean_ppk

    def _resolve_evaluators(
        self, evaluator_cfgs: list[dict]
    ) -> tuple[list[tuple[dict, Any]], list[dict], list[str]]:
        builtin_specs: list[tuple[dict, Any]] = []
        plugin_cfgs: list[dict] = []
        run_skipped: list[str] = []
        factories: dict[str, Any] = {}
        from core.evaluators.pass_rules import with_default_pass_rule

        if self.use_builtins:
            from core.evaluators.builtin import BUILTIN_EVALUATOR_FACTORIES

            factories = BUILTIN_EVALUATOR_FACTORIES
        for cfg in evaluator_cfgs:
            cfg_dict = cfg if isinstance(cfg, dict) else {}
            name = cfg_dict.get("name")
            factory = factories.get(name) if name else None
            if factory is None:
                plugin_cfgs.append(cfg_dict)
                continue
            try:
                cfg_dict = with_default_pass_rule(cfg_dict)
                instance = build_evaluator(name, factory, cfg_dict, self.llm_adapter)
            except JudgeAdapterRequired as e:
                run_skipped.append(f"{name}: {e}")
                continue
            if (
                getattr(instance, "needs_llm", False)
                and getattr(instance, "llm_adapter", None) is None
            ):
                run_skipped.append(f"{name}: {NO_JUDGE_REASON}")
                continue
            builtin_specs.append((cfg_dict, instance))
        return builtin_specs, plugin_cfgs, run_skipped

    async def _run_plugin_evals(
        self, response: str, context: dict[str, Any]
    ) -> list[Score]:
        raw_scores = self.pm.hook.run_eval(response=response, context=context)
        scores: list[Score] = []
        for idx, item in enumerate(raw_scores):
            if inspect.isawaitable(item):
                try:
                    score = await item
                except BaseException:
                    for remaining in raw_scores[idx + 1 :]:
                        if inspect.iscoroutine(remaining):
                            remaining.close()
                    raise
            else:
                score = item
            if score is not None:
                scores.append(score)
        return scores

    async def _call_agent_turn(
        self,
        prompt: str,
        target: str,
        *,
        messages: list[dict[str, str]],
        tools: list[dict] | None = None,
        tool_choice: str | dict | None = None,
    ) -> Any:
        kwargs: dict[str, Any] = {}
        try:
            params = inspect.signature(self.call_agent).parameters
            has_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            if has_var_kw or "messages" in params:
                kwargs["messages"] = messages
            if tools:
                if has_var_kw or "tools" in params:
                    kwargs["tools"] = tools
                if has_var_kw or "tool_choice" in params:
                    kwargs["tool_choice"] = tool_choice
        except (TypeError, ValueError):
            kwargs["messages"] = messages
            if tools:
                kwargs["tools"] = tools
                kwargs["tool_choice"] = tool_choice
        return await self.call_agent(prompt, target, **kwargs)

    def _persist_case_results(
        self,
        dataset: Dataset | ConversationDataset,
        scored_tests: list[Any],
        attempts_by_case: list[list[_AttemptRecord]],
        cases: list[CaseOutcome],
        run_id: str,
        started_at: datetime,
    ) -> None:
        if not isinstance(self.storage, CaseResultStore):
            return
        for t, case_recs, outcome in zip(scored_tests, attempts_by_case, cases):
            ok_attempts = [a for a in case_recs if not a.target_error and a.results]
            if not ok_attempts:
                continue
            agg_results = [r for a in ok_attempts for r in a.results]
            first_chat = next(
                (a.chat for a in ok_attempts if a.chat is not None), None
            )
            case_rec = build_record(
                dataset=dataset.name,
                target_id=dataset.result_target_id,
                case=t.id,
                case_hash_hex=case_hash(t),
                results=agg_results,
                run_id=run_id,
                at=started_at.isoformat(),
                provider=first_chat.provider if first_chat else None,
                model=first_chat.model if first_chat else None,
                passed_override=outcome.passed,
            )
            if case_rec is not None:
                self.storage.put_case_results([case_rec])

    async def execute(
        self,
        dataset: Dataset | ConversationDataset,
        on_test_done: Callable[[], None] | None = None,
        repeat: int = 1,
        k: int | None = None,
    ) -> Run:
        if isinstance(dataset, ConversationDataset):
            return await self.execute_conversation(
                dataset, on_test_done=on_test_done, repeat=repeat, k=k
            )
        repeat, k_val = self._validate_repeat_k(repeat, k)
        started_at = datetime.now(timezone.utc)
        run_id = str(uuid.uuid4())[:8]
        results: list[Result] = []

        # --- resolve builtin evaluators once per run ---
        # Entries in dataset.evaluators whose name matches a builtin factory
        # are instantiated here and scored directly, correctly paired with
        # their own config. Entries with no factory remain "plugin configs":
        # pluggy scores are paired against those (by Score.metadata
        # evaluator_id when present, else positionally among themselves) —
        # never against builtin configs, which is the old mislabeling bug.
        builtin_specs, plugin_cfgs, run_skipped = self._resolve_evaluators(
            dataset.evaluators
        )

        is_sequential = self.concurrency_mode == "sequential" or self.max_workers == 1
        worker_count = 1 if is_sequential else self.max_workers
        sem = asyncio.Semaphore(worker_count)

        def _note_skip(msg: str) -> None:
            if msg not in run_skipped:
                run_skipped.append(msg)

        async def run_one(test, attempt_index: int) -> _AttemptRecord:
            async with sem:
                # --- observability: pre-call ids ---
                invocation_id = str(uuid.uuid4())
                req_artifact_id = str(uuid.uuid4())
                resp_artifact_id = str(uuid.uuid4())

                # Per-invocation EventSink: prevents tool-event interleaving
                # and drain() races when multiple tests run concurrently under
                # asyncio.gather. Each test gets its own buffer; nothing is
                # shared across the task set.
                invocation_sink = EventSink()

                t0 = datetime.now(timezone.utc)
                # Provide the per-invocation sink so plugins/wrappers can emit
                # tool events via:
                #   context["event_sink"].emit_tool_call(tool_name, args, ...)
                run_ctx: dict[str, Any] = {
                    "invocation_id": invocation_id,
                    "run_id": run_id,
                    "test_id": test.id,
                    "attempt_index": attempt_index,
                    "event_sink": invocation_sink,
                    "retrieval_context": test.retrieval_context,
                    "expected_output": test.expected_output,
                    "planned_steps": test.planned_steps,
                    "expected_tools": test.expected_tools,
                    "expected_args": test.expected_args,
                    "metadata": test.metadata,
                }
                self.pm.hook.before_eval(test_id=test.id, context=run_ctx)
                chat: ChatResult | None = None
                target_error: str | None = None
                try:
                    if test.tools:
                        extra = (
                            {"tool_replies": test.tool_replies}
                            if test.tool_replies is not None else {}
                        )
                        raw_response = await self.call_agent(
                            test.input, dataset.target,
                            tools=test.tools, tool_choice=test.tool_choice,
                            **extra,
                        )
                    else:
                        raw_response = await self.call_agent(
                            test.input, dataset.target
                        )
                except TargetError as e:
                    raw_response, target_error = "", str(e)
                retrieval_context = test.retrieval_context
                if isinstance(raw_response, ChatResult):
                    chat = raw_response
                    response = chat.text
                    if chat.retrieval_context is not None:
                        retrieval_context = chat.retrieval_context
                else:
                    response = raw_response
                if chat is not None:
                    # One request, log what came back: calls are recorded in
                    # reply order; nothing is executed.
                    for idx, call in enumerate(chat.tool_calls):
                        invocation_sink.emit_tool_call(
                            call.name,
                            call.args,
                            step_index=idx,
                            raw_args=call.raw_args,
                        )
                    # Stepwise run: same log, plus the scripted reply each
                    # call received and the model turn that made it.
                    for st in chat.tool_steps:
                        evt = invocation_sink.events[st.step_index]
                        evt.turn_index = st.turn_index
                        evt.blocked = st.blocked
                        if st.is_error:
                            evt.error = st.reply
                        else:
                            evt.result = st.reply
                eval_ctx = {
                    "test": test.model_dump(),
                    **run_ctx,
                    "retrieval_context": retrieval_context,
                    # Refused calls never happened: evaluators get them apart.
                    "tool_events": run_ctx.get(
                        "tool_events",
                        [e for e in invocation_sink.events if not e.blocked],
                    ),
                    "blocked_tool_events": [
                        e for e in invocation_sink.events if e.blocked
                    ],
                    "stop_reason": chat.stop_reason if chat is not None else None,
                }

                # (config, score) pairs — pairing is by construction for
                # builtins and by evaluator_id/position-among-plugin-configs
                # for pluggy scores (alignment fix).
                paired: list[tuple[dict, Score]] = []
                judge_usage_records: list[UsageRecord] = []

                for cfg_dict, instance in ([] if target_error else builtin_specs):
                    evaluate = getattr(instance, "evaluate", None)
                    run_case = getattr(instance, "run_case", None)
                    if callable(run_case):
                        # Per-case evaluators (code_tests, exact_match, …)
                        # read test-case fields such as tests/expected_output.
                        score = await asyncio.to_thread(
                            run_case, response, test.model_dump()
                        )
                    elif (
                        callable(evaluate)
                        and asyncio.iscoroutinefunction(evaluate)
                        and getattr(instance, "needs_llm", True)
                    ):
                        judge_ctx = {
                            k: v
                            for k, v in eval_ctx.items()
                            if k not in ("test", "invocation_id")
                        }
                        why = case_missing_input_reason(
                            cfg_dict.get("name", ""), cfg_dict, judge_ctx
                        )
                        if why is not None:
                            _note_skip(f"{test.id} ({cfg_dict.get('name')}): {why}")
                            continue
                        score, judge_usage = await run_judge_with_usage(
                            instance,
                            test.input,
                            response,
                            invocation_id=invocation_id,
                            **judge_ctx,
                        )
                        judge_usage_records.extend(judge_usage)
                    else:
                        with UsageCollector(instance) as collector:
                            score = instance.run(response)
                        judge_usage_records.extend(
                            collector.to_usage_records(invocation_id=invocation_id)
                        )
                    if score is None:
                        continue  # evaluator not applicable to this case
                    paired.append((cfg_dict, score))

                if target_error:
                    paired.append((
                        {"name": "target", "mode": "binary"},
                        Score(value=0.0, reason=f"target error: {target_error}"),
                    ))
                    plugin_scores: list[Score] = []
                else:
                    plugin_scores = await self._run_plugin_evals(
                        response=response,
                        context=eval_ctx,
                    )
                cfg_by_name = {
                    c.get("name"): c for c in plugin_cfgs if c.get("name")
                }
                for idx, score in enumerate(plugin_scores):
                    meta_id = (score.metadata or {}).get("evaluator_id")
                    if meta_id and meta_id in cfg_by_name:
                        cfg = cfg_by_name[meta_id]
                    elif idx < len(plugin_cfgs):
                        cfg = plugin_cfgs[idx]
                    else:
                        cfg = {}
                    paired.append((cfg, score))

                if not paired:
                    _note_skip(f"{test.id}: no evaluator applied to this case")

                t1 = datetime.now(timezone.utc)
                duration_ms = int((t1 - t0).total_seconds() * 1000)

                test_results: list[Result] = []
                ev_results: list[EvaluatorResult] = []
                passed_all = True
                applicable_count = 0
                category, added = case_labels(test.metadata)

                for ev_config, score in paired:
                    ev_name = ev_config.get("name", "unknown")
                    mode_val = ev_config.get("mode", "binary")
                    min_score = ev_config.get("min_score", self.min_score)

                    r = Result(
                        test_id=test.id,
                        evaluator=ev_name,
                        score=score,
                        mode=mode_val,
                        min_score=min_score,
                        duration_ms=duration_ms,
                        attempt_index=attempt_index,
                    )
                    self.pm.hook.after_eval(test_id=test.id, score=score, context=run_ctx)
                    test_results.append(r)

                    if (score.metadata or {}).get("applicable") is not False:
                        applicable_count += 1
                        if not r.passed:
                            passed_all = False

                    ev_results.append(EvaluatorResult(
                        evaluator_result_id=str(uuid.uuid4()),
                        invocation_id=invocation_id,
                        evaluator=ev_name,
                        mode=mode_val,
                        min_score=min_score,
                        score_value=score.value,
                        passed=r.passed,
                        reason=score.reason,
                        duration_ms=duration_ms,
                    ))

                if paired and applicable_count == 0:
                    run_skipped.append(f"{test.id}: all evaluators N/A")

                case_scored = applicable_count > 0
                attempt_outcome = CaseOutcome(
                    test_id=test.id,
                    category=category,
                    added=added,
                    scored=case_scored,
                    passed=case_scored and passed_all,
                )

                # --- observability: persist if storage wired ---
                if self.storage is not None:
                    req_json = json.dumps({"input": test.input})
                    req_artifact = Artifact(
                        artifact_id=req_artifact_id,
                        kind="request",
                        content_type="application/json",
                        storage_backend="inline",
                        json_content=req_json,
                        size_bytes=len(req_json.encode()),
                        created_at=t0,
                    )
                    resp_artifact = Artifact(
                        artifact_id=resp_artifact_id,
                        kind="response",
                        content_type="text/plain",
                        storage_backend="inline",
                        text_content=response,
                        size_bytes=len(response.encode()),
                        created_at=t1,
                    )
                    invocation = Invocation(
                        invocation_id=invocation_id,
                        run_id=run_id,
                        source="offline_run",
                        dataset=dataset.name,
                        test_id=test.id,
                        target=dataset.target,
                        started_at=t0,
                        duration_ms=duration_ms,
                        status=(
                            "upstream_error" if target_error
                            else "pass" if passed_all else "fail"
                        ),
                        request_artifact_id=req_artifact_id,
                        response_artifact_id=resp_artifact_id,
                        provider=chat.provider if chat else None,
                        model=chat.model if chat else None,
                        attempt_index=attempt_index,
                    )
                    artifacts = [req_artifact, resp_artifact]
                    if retrieval_context:
                        retrieval_id = str(uuid.uuid4())
                        artifacts.append(Artifact(
                            artifact_id=retrieval_id,
                            kind="retrieval",
                            content_type="text/plain",
                            storage_backend="inline",
                            text_content=retrieval_context,
                            size_bytes=len(retrieval_context.encode()),
                            created_at=t0,
                        ))
                        invocation.retrieval_artifact_id = retrieval_id
                    meta: dict[str, Any] = {}
                    if category is not None:
                        meta["category"] = category
                    if added is not None:
                        meta["added"] = added
                    if target_error:
                        meta["error"] = target_error
                    if chat is not None:
                        meta["finish_reason"] = chat.finish_reason
                        meta["latency_ms"] = chat.latency_ms
                        if chat.stop_reason is not None:
                            meta["stop_reason"] = chat.stop_reason
                        if chat.reasoning:
                            reasoning_id = str(uuid.uuid4())
                            artifacts.append(Artifact(
                                artifact_id=reasoning_id,
                                kind="reasoning",
                                content_type="text/plain",
                                storage_backend="inline",
                                text_content=chat.reasoning,
                                size_bytes=len(chat.reasoning.encode()),
                                created_at=t1,
                            ))
                            meta["reasoning_artifact_id"] = reasoning_id
                    if meta:
                        invocation.metadata_json = json.dumps(meta)
                    self.storage.save_invocation(invocation, ev_results, artifacts)
                    usage_row = self._usage_record(invocation_id, chat, raw_response)
                    if usage_row is not None:
                        self.storage.save_usage_record(usage_row)
                    for judge_usage_row in judge_usage_records:
                        self.storage.save_usage_record(judge_usage_row)
                    # Drain the per-invocation sink and persist ToolCall rows
                    # linked to this invocation. Drain isolation is guaranteed
                    # because each task owns its own sink instance.
                    tool_events = invocation_sink.drain()
                    if tool_events:
                        self.storage.save_tool_calls(invocation_id, tool_events)

                if on_test_done is not None:
                    on_test_done()
                return _AttemptRecord(
                    results=test_results,
                    outcome=attempt_outcome,
                    target_error=target_error,
                    chat=chat,
                )

        scored_tests = dataset.scored_tests()
        attempts_by_case: list[list[_AttemptRecord]] = []
        gate_fields: dict[str, Any] = {}
        if dataset.preflight is not None:
            gate = await run_gated(
                scored_tests,
                dataset.preflight,
                repeat=repeat,
                width=worker_count,
                run_attempt=run_one,
                case_outcome=lambda recs: self._aggregate_repeat_outcomes(
                    [[a.outcome for a in recs]], k=1
                )[0][0],
            )
            scored_tests = gate.tests
            attempts_by_case = gate.attempts_by_case
            gate_fields = gate.run_fields
            for recs in attempts_by_case:
                for rec in recs:
                    results.extend(rec.results)
        elif is_sequential:
            for t in scored_tests:
                case_recs: list[_AttemptRecord] = []
                for attempt_index in range(repeat):
                    rec = await run_one(t, attempt_index)
                    case_recs.append(rec)
                    results.extend(rec.results)
                attempts_by_case.append(case_recs)
        else:
            flat = await asyncio.gather(*[
                run_one(t, attempt_index)
                for t in scored_tests
                for attempt_index in range(repeat)
            ])
            attempts_by_case = [
                list(flat[i * repeat : (i + 1) * repeat])
                for i in range(len(scored_tests))
            ]
            for rec in flat:
                results.extend(rec.results)

        cases, mean_p1, mean_pk, mean_ppk = self._aggregate_repeat_outcomes(
            [[a.outcome for a in case_recs] for case_recs in attempts_by_case],
            k=k_val,
        )

        # --- per-case results: one aggregate record per case; first result
        # stands, all-upstream-error and unscored cases are not recorded.
        self._persist_case_results(
            dataset, scored_tests, attempts_by_case, cases, run_id, started_at
        )

        t_end = datetime.now(timezone.utc)
        passed = all(r.passed for r in results) if results else True
        return Run(
            run_id=run_id,
            dataset=dataset.name,
            target=dataset.target,
            results=results,
            started_at=started_at,
            duration_ms=int((t_end - started_at).total_seconds() * 1000),
            passed=passed,
            skipped=run_skipped,
            cases=cases,
            categories=category_scores(cases),
            repeat=repeat,
            k=k_val,
            pass_at_1=mean_p1,
            pass_at_k=mean_pk,
            pass_pow_k=mean_ppk,
            **gate_fields,
        )

    async def execute_conversation(
        self,
        dataset: ConversationDataset,
        *,
        on_test_done: Callable[[], None] | None = None,
        repeat: int = 1,
        k: int | None = None,
    ) -> Run:
        repeat, k_val = self._validate_repeat_k(repeat, k)
        scored_tests = dataset.scored_tests()
        if (
            any(bool(t.goal and t.goal.strip()) for t in scored_tests)
            and self.llm_adapter is None
        ):
            raise JudgeConfigError(
                "goal-driven multi-turn cases require a configured judge/simulator model "
                "(EVA_JUDGE_MODEL or judge.model)"
            )
        started_at = datetime.now(timezone.utc)
        run_id = str(uuid.uuid4())[:8]
        results: list[Result] = []

        builtin_specs, plugin_cfgs, run_skipped = self._resolve_evaluators(
            dataset.evaluators
        )
        per_turn_specs = [
            (cfg, inst) for cfg, inst in builtin_specs if cfg.get("name") in JUDGE_PER_TURN
        ]
        conv_specs = [
            (cfg, inst) for cfg, inst in builtin_specs if cfg.get("name") not in JUDGE_PER_TURN
        ]

        is_sequential = self.concurrency_mode == "sequential" or self.max_workers == 1
        worker_count = 1 if is_sequential else self.max_workers
        sem = asyncio.Semaphore(worker_count)

        def _note_skip(msg: str) -> None:
            if msg not in run_skipped:
                run_skipped.append(msg)

        async def run_one(
            test: ConversationTestCase, attempt_index: int
        ) -> _AttemptRecord:
            async with sem:
                invocation_id = str(uuid.uuid4())
                req_artifact_id = str(uuid.uuid4())
                resp_artifact_id = str(uuid.uuid4())
                transcript_artifact_id = str(uuid.uuid4())
                invocation_sink = EventSink()

                t0 = datetime.now(timezone.utc)
                run_ctx: dict[str, Any] = {
                    "invocation_id": invocation_id,
                    "run_id": run_id,
                    "test_id": test.id,
                    "attempt_index": attempt_index,
                    "event_sink": invocation_sink,
                    "retrieval_context": test.retrieval_context,
                    "expected_output": test.expected_output,
                    "expected_tools": test.expected_tools,
                    "expected_args": test.expected_args,
                    "persona": test.persona,
                    "goal": test.goal,
                    "metadata": test.metadata,
                }
                self.pm.hook.before_eval(test_id=test.id, context=run_ctx)

                history: list[dict[str, str]] = []
                live_turn_index = 0
                last_prompt = ""
                last_response = ""
                retrieval_context = test.retrieval_context
                agent_usage_records: list[UsageRecord] = []
                sim_usage_records: list[UsageRecord] = []
                judge_usage_records: list[UsageRecord] = []
                last_chat: ChatResult | None = None
                target_error: str | None = None
                sim_error: str | None = None
                tool_step_index = 0
                paired: list[tuple[dict, Score, int | None]] = []

                async def _run_user_turn(user_msg: str) -> bool:
                    nonlocal last_prompt, last_response, retrieval_context
                    nonlocal last_chat, target_error, tool_step_index, live_turn_index

                    history.append({"role": "user", "content": user_msg})
                    last_prompt = user_msg
                    try:
                        raw_response = await self._call_agent_turn(
                            user_msg,
                            dataset.target,
                            messages=list(history),
                            tools=test.tools,
                            tool_choice=test.tool_choice,
                        )
                    except TargetError as e:
                        target_error = str(e)
                        return False

                    turn_chat: ChatResult | None = None
                    if isinstance(raw_response, ChatResult):
                        turn_chat = raw_response
                        last_chat = turn_chat
                        reply_text = turn_chat.text
                        if turn_chat.retrieval_context is not None:
                            retrieval_context = turn_chat.retrieval_context
                        for call in turn_chat.tool_calls:
                            invocation_sink.emit_tool_call(
                                call.name,
                                call.args,
                                step_index=tool_step_index,
                                raw_args=call.raw_args,
                                turn_index=live_turn_index,
                            )
                            tool_step_index += 1
                    else:
                        reply_text = raw_response

                    usage_row = self._usage_record(invocation_id, turn_chat, raw_response)
                    if usage_row is not None:
                        agent_usage_records.append(usage_row)

                    history.append({"role": "assistant", "content": reply_text})
                    last_response = reply_text

                    prior_history = list(history[:-1])
                    turn_eval_ctx: dict[str, Any] = {
                        **run_ctx,
                        "retrieval_context": retrieval_context,
                        "conversation_history": prior_history,
                        "turn_index": live_turn_index,
                        "tool_events": list(invocation_sink.events),
                    }
                    for cfg_dict, instance in per_turn_specs:
                        judge_ctx = {
                            k: v
                            for k, v in turn_eval_ctx.items()
                            if k not in ("test", "invocation_id")
                        }
                        why = case_missing_input_reason(
                            cfg_dict.get("name", ""), cfg_dict, judge_ctx
                        )
                        if why is not None:
                            _note_skip(f"{test.id} ({cfg_dict.get('name')}): {why}")
                            continue
                        score, judge_usage = await run_judge_with_usage(
                            instance,
                            user_msg,
                            reply_text,
                            invocation_id=invocation_id,
                            **judge_ctx,
                        )
                        judge_usage_records.extend(judge_usage)
                        if score is None:
                            continue
                        paired.append((cfg_dict, score, live_turn_index))

                    live_turn_index += 1
                    return True

                if test.goal and test.goal.strip():
                    for turn in test.turns:
                        history.append({"role": turn.role, "content": turn.content})
                        if turn.role == "user":
                            last_prompt = turn.content
                        elif turn.role == "assistant":
                            last_response = turn.content
                    persona = test.persona or DEFAULT_PERSONA
                    simulator = UserSimulator(self.llm_adapter)
                    for _ in range(test.max_turns):
                        try:
                            user_msg, sim_usage = await simulator.next_turn(
                                persona,
                                test.goal,
                                list(history),
                                invocation_id=invocation_id,
                            )
                        except Exception as e:
                            msg = (str(e).strip().splitlines() or [""])[0]
                            sim_error = f"{type(e).__name__}: {msg}".rstrip(": ")
                            break
                        if sim_usage is not None:
                            sim_usage_records.append(sim_usage)
                        if user_msg is None:
                            break
                        if not await _run_user_turn(user_msg):
                            break
                else:
                    for turn in test.turns:
                        if turn.role in ("system", "assistant"):
                            history.append({"role": turn.role, "content": turn.content})
                            continue
                        if not await _run_user_turn(turn.content):
                            break

                eval_ctx = {
                    "test": test.model_dump(),
                    **run_ctx,
                    "retrieval_context": retrieval_context,
                    "conversation_history": list(history),
                    "tool_events": run_ctx.get(
                        "tool_events", list(invocation_sink.events)
                    ),
                }

                if target_error:
                    paired.append((
                        {"name": "target", "mode": "binary"},
                        Score(value=0.0, reason=f"target error: {target_error}"),
                        None,
                    ))
                    plugin_scores: list[Score] = []
                elif sim_error:
                    paired.append((
                        {"name": "user_simulator", "mode": "binary"},
                        Score(value=0.0, reason=f"user simulator error: {sim_error}"),
                        None,
                    ))
                    plugin_scores = []
                else:
                    for cfg_dict, instance in conv_specs:
                        ev_name = cfg_dict.get("name", "")
                        eval_instance = instance
                        if ev_name == "role_adherence" and test.persona:
                            from core.evaluators.llm_judge import RoleAdherenceEvaluator

                            eval_instance = RoleAdherenceEvaluator(
                                llm_adapter=getattr(instance, "llm", self.llm_adapter),
                                persona=test.persona,
                            )
                        evaluate = getattr(eval_instance, "evaluate", None)
                        run_case = getattr(eval_instance, "run_case", None)
                        if callable(run_case):
                            score = await asyncio.to_thread(
                                run_case, last_response, test.model_dump()
                            )
                        elif (
                            callable(evaluate)
                            and asyncio.iscoroutinefunction(evaluate)
                            and getattr(eval_instance, "needs_llm", True)
                        ):
                            judge_ctx = {
                                k: v
                                for k, v in eval_ctx.items()
                                if k not in ("test", "invocation_id")
                            }
                            why = case_missing_input_reason(
                                ev_name, cfg_dict, judge_ctx
                            )
                            if why is not None:
                                _note_skip(f"{test.id} ({ev_name}): {why}")
                                continue
                            score, judge_usage = await run_judge_with_usage(
                                eval_instance,
                                last_prompt,
                                last_response,
                                invocation_id=invocation_id,
                                **judge_ctx,
                            )
                            judge_usage_records.extend(judge_usage)
                        else:
                            with UsageCollector(eval_instance) as collector:
                                score = eval_instance.run(last_response)
                            judge_usage_records.extend(
                                collector.to_usage_records(invocation_id=invocation_id)
                            )
                        if score is None:
                            continue
                        paired.append((cfg_dict, score, None))

                    plugin_scores = await self._run_plugin_evals(
                        response=last_response,
                        context=eval_ctx,
                    )

                cfg_by_name = {
                    c.get("name"): c for c in plugin_cfgs if c.get("name")
                }
                for idx, score in enumerate(plugin_scores):
                    meta_id = (score.metadata or {}).get("evaluator_id")
                    if meta_id and meta_id in cfg_by_name:
                        cfg = cfg_by_name[meta_id]
                    elif idx < len(plugin_cfgs):
                        cfg = plugin_cfgs[idx]
                    else:
                        cfg = {}
                    paired.append((cfg, score, None))

                if not paired:
                    _note_skip(f"{test.id}: no evaluator applied to this case")

                t1 = datetime.now(timezone.utc)
                duration_ms = int((t1 - t0).total_seconds() * 1000)

                test_results: list[Result] = []
                ev_results: list[EvaluatorResult] = []
                passed_all = True
                applicable_count = 0
                category, added = case_labels(test.metadata)

                for ev_config, score, turn_idx in paired:
                    ev_name = ev_config.get("name", "unknown")
                    mode_val = ev_config.get("mode", "binary")
                    min_score = ev_config.get("min_score", self.min_score)

                    r = Result(
                        test_id=test.id,
                        evaluator=ev_name,
                        score=score,
                        mode=mode_val,
                        min_score=min_score,
                        duration_ms=duration_ms,
                        attempt_index=attempt_index,
                        turn_index=turn_idx,
                    )
                    self.pm.hook.after_eval(test_id=test.id, score=score, context=run_ctx)
                    test_results.append(r)

                    if (score.metadata or {}).get("applicable") is not False:
                        applicable_count += 1
                        if not r.passed:
                            passed_all = False

                    ev_results.append(EvaluatorResult(
                        evaluator_result_id=str(uuid.uuid4()),
                        invocation_id=invocation_id,
                        evaluator=ev_name,
                        mode=mode_val,
                        min_score=min_score,
                        score_value=score.value,
                        passed=r.passed,
                        reason=score.reason,
                        duration_ms=duration_ms,
                        turn_index=turn_idx,
                    ))

                if paired and applicable_count == 0:
                    _note_skip(f"{test.id}: all evaluators N/A")

                case_scored = applicable_count > 0
                attempt_outcome = CaseOutcome(
                    test_id=test.id,
                    category=category,
                    added=added,
                    scored=case_scored,
                    passed=case_scored and passed_all,
                )

                if self.storage is not None:
                    req_payload: dict[str, Any] = {
                        "turns": [t.model_dump() for t in test.turns],
                    }
                    if test.goal:
                        req_payload["goal"] = test.goal
                        req_payload["persona"] = test.persona or DEFAULT_PERSONA
                        req_payload["max_turns"] = test.max_turns
                    req_json = json.dumps(req_payload, ensure_ascii=False)
                    req_artifact = Artifact(
                        artifact_id=req_artifact_id,
                        kind="request",
                        content_type="application/json",
                        storage_backend="inline",
                        json_content=req_json,
                        size_bytes=len(req_json.encode("utf-8")),
                        created_at=t0,
                    )
                    resp_artifact = Artifact(
                        artifact_id=resp_artifact_id,
                        kind="response",
                        content_type="text/plain",
                        storage_backend="inline",
                        text_content=last_response,
                        size_bytes=len(last_response.encode("utf-8")),
                        created_at=t1,
                    )
                    transcript_json = json.dumps(history, ensure_ascii=False)
                    transcript_artifact = Artifact(
                        artifact_id=transcript_artifact_id,
                        kind="transcript",
                        content_type="application/json",
                        storage_backend="inline",
                        json_content=transcript_json,
                        size_bytes=len(transcript_json.encode("utf-8")),
                        created_at=t1,
                    )
                    invocation = Invocation(
                        invocation_id=invocation_id,
                        run_id=run_id,
                        source="offline_run",
                        dataset=dataset.name,
                        test_id=test.id,
                        target=dataset.target,
                        started_at=t0,
                        duration_ms=duration_ms,
                        status=(
                            "upstream_error" if target_error
                            else "pass" if passed_all else "fail"
                        ),
                        request_artifact_id=req_artifact_id,
                        response_artifact_id=resp_artifact_id,
                        transcript_artifact_id=transcript_artifact_id,
                        provider=last_chat.provider if last_chat else None,
                        model=last_chat.model if last_chat else None,
                        attempt_index=attempt_index,
                    )
                    artifacts = [req_artifact, resp_artifact, transcript_artifact]
                    if retrieval_context:
                        retrieval_id = str(uuid.uuid4())
                        artifacts.append(Artifact(
                            artifact_id=retrieval_id,
                            kind="retrieval",
                            content_type="text/plain",
                            storage_backend="inline",
                            text_content=retrieval_context,
                            size_bytes=len(retrieval_context.encode("utf-8")),
                            created_at=t1,
                        ))
                        invocation.retrieval_artifact_id = retrieval_id
                    meta: dict[str, Any] = {}
                    if category is not None:
                        meta["category"] = category
                    if added is not None:
                        meta["added"] = added
                    if target_error:
                        meta["error"] = target_error
                    elif sim_error:
                        meta["error"] = sim_error
                    if last_chat is not None:
                        meta["finish_reason"] = last_chat.finish_reason
                        meta["latency_ms"] = last_chat.latency_ms
                        if last_chat.reasoning:
                            reasoning_id = str(uuid.uuid4())
                            artifacts.append(Artifact(
                                artifact_id=reasoning_id,
                                kind="reasoning",
                                content_type="text/plain",
                                storage_backend="inline",
                                text_content=last_chat.reasoning,
                                size_bytes=len(last_chat.reasoning.encode("utf-8")),
                                created_at=t1,
                            ))
                            meta["reasoning_artifact_id"] = reasoning_id
                    if meta:
                        invocation.metadata_json = json.dumps(meta)
                    self.storage.save_invocation(invocation, ev_results, artifacts)
                    for agent_usage_row in agent_usage_records:
                        self.storage.save_usage_record(agent_usage_row)
                    for sim_usage_row in sim_usage_records:
                        self.storage.save_usage_record(sim_usage_row)
                    for judge_usage_row in judge_usage_records:
                        self.storage.save_usage_record(judge_usage_row)
                    tool_events = invocation_sink.drain()
                    if tool_events:
                        self.storage.save_tool_calls(invocation_id, tool_events)

                if on_test_done is not None:
                    on_test_done()
                return _AttemptRecord(
                    results=test_results,
                    outcome=attempt_outcome,
                    target_error=target_error,
                    chat=last_chat,
                )

        attempts_by_case: list[list[_AttemptRecord]] = []
        if is_sequential:
            for t in scored_tests:
                case_recs: list[_AttemptRecord] = []
                for attempt_index in range(repeat):
                    rec = await run_one(t, attempt_index)
                    case_recs.append(rec)
                    results.extend(rec.results)
                attempts_by_case.append(case_recs)
        else:
            flat = await asyncio.gather(*[
                run_one(t, attempt_index)
                for t in scored_tests
                for attempt_index in range(repeat)
            ])
            attempts_by_case = [
                list(flat[i * repeat : (i + 1) * repeat])
                for i in range(len(scored_tests))
            ]
            for rec in flat:
                results.extend(rec.results)

        cases, mean_p1, mean_pk, mean_ppk = self._aggregate_repeat_outcomes(
            [[a.outcome for a in case_recs] for case_recs in attempts_by_case],
            k=k_val,
        )

        self._persist_case_results(
            dataset, scored_tests, attempts_by_case, cases, run_id, started_at
        )

        t_end = datetime.now(timezone.utc)
        passed = all(r.passed for r in results) if results else True
        return Run(
            run_id=run_id,
            dataset=dataset.name,
            target=dataset.target,
            results=results,
            started_at=started_at,
            duration_ms=int((t_end - started_at).total_seconds() * 1000),
            passed=passed,
            skipped=run_skipped,
            cases=cases,
            categories=category_scores(cases),
            repeat=repeat,
            k=k_val,
            pass_at_1=mean_p1,
            pass_at_k=mean_pk,
            pass_pow_k=mean_ppk,
        )
