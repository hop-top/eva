# tests/unit/test_runner.py
import pytest
from unittest.mock import AsyncMock
from core.runner import Runner
from core.dataset import Dataset, EvaTestCase
from core.models import Score
from core.plugins import EvaPlugin, EvaSpec


class AlwaysPassPlugin(EvaPlugin):
    @EvaSpec.hook_impl
    def run_eval(self, response: str, context: dict) -> Score:
        return Score(value=1.0)


class AlwaysFailPlugin(EvaPlugin):
    @EvaSpec.hook_impl
    def run_eval(self, response: str, context: dict) -> Score:
        return Score(value=0.0, reason="always fails")


DATASET = Dataset(
    name="test_suite",
    target="http://fake-agent/chat",
    evaluators=[{"name": "always_pass", "mode": "binary"}],
    tests=[
        EvaTestCase(id="t1", input="hello"),
        EvaTestCase(id="t2", input="world"),
    ],
)


@pytest.mark.asyncio
async def test_runner_all_pass():
    from core.plugins import make_manager
    pm = make_manager()
    pm.register(AlwaysPassPlugin())

    async def fake_call(input: str, target: str) -> str:
        return "ok response"

    runner = Runner(pm=pm, call_agent=fake_call)
    run = await runner.execute(DATASET)
    assert run.passed is True
    assert len(run.results) == 2


@pytest.mark.asyncio
async def test_runner_one_fail():
    from core.plugins import make_manager
    pm = make_manager()
    pm.register(AlwaysFailPlugin())

    async def fake_call(input: str, target: str) -> str:
        return "bad response"

    runner = Runner(pm=pm, call_agent=fake_call)
    run = await runner.execute(DATASET)
    assert run.passed is False


@pytest.mark.asyncio
async def test_runner_records_duration():
    from core.plugins import make_manager
    pm = make_manager()
    pm.register(AlwaysPassPlugin())

    async def fake_call(input: str, target: str) -> str:
        return "ok"

    runner = Runner(pm=pm, call_agent=fake_call)
    run = await runner.execute(DATASET)
    assert run.duration_ms >= 0
    assert all(r.duration_ms >= 0 for r in run.results)


@pytest.mark.asyncio
async def test_runner_run_is_timezone_aware_and_storable(tmp_path):
    from datetime import timedelta
    from core.plugins import make_manager
    from core.storage import SqliteStorage
    pm = make_manager()
    pm.register(AlwaysPassPlugin())

    async def fake_call(input: str, target: str) -> str:
        return "ok"

    runner = Runner(pm=pm, call_agent=fake_call)
    run = await runner.execute(DATASET)
    assert run.started_at.utcoffset() == timedelta(0)

    storage = SqliteStorage(db_url=f"sqlite:///{tmp_path}/runner.db")
    storage.save_run(run)
    assert storage.get_run(run.run_id) is not None


# ---------------------------------------------------------------------------
# T-0027: mode/min_score wiring from evaluator config
# ---------------------------------------------------------------------------

DATASET_THRESHOLD = Dataset(
    name="threshold_suite",
    target="http://fake-agent/chat",
    evaluators=[{"name": "my_eval", "mode": "threshold", "min_score": 0.6}],
    tests=[EvaTestCase(id="t1", input="hello")],
)


@pytest.mark.asyncio
async def test_runner_reads_mode_from_evaluator_config():
    from core.plugins import make_manager
    pm = make_manager()
    pm.register(AlwaysPassPlugin())

    async def fake_call(input: str, target: str) -> str:
        return "ok"

    runner = Runner(pm=pm, call_agent=fake_call)
    run = await runner.execute(DATASET_THRESHOLD)
    assert run.results[0].mode == "threshold"
    assert run.results[0].min_score == pytest.approx(0.6)
    assert run.results[0].evaluator == "my_eval"


@pytest.mark.asyncio
async def test_runner_reads_min_score_from_evaluator_config():
    """Score 1.0 with threshold 0.6 → passed."""
    from core.plugins import make_manager
    pm = make_manager()
    pm.register(AlwaysPassPlugin())

    async def fake_call(input: str, target: str) -> str:
        return "ok"

    runner = Runner(pm=pm, call_agent=fake_call)
    run = await runner.execute(DATASET_THRESHOLD)
    assert run.results[0].passed is True


@pytest.mark.asyncio
async def test_runner_fallback_min_score_from_constructor():
    """No min_score in config → use constructor default."""
    from core.plugins import make_manager
    pm = make_manager()
    pm.register(AlwaysPassPlugin())

    dataset = Dataset(
        name="no_min_score",
        target="http://fake",
        evaluators=[{"name": "x", "mode": "threshold"}],
        tests=[EvaTestCase(id="t1", input="hi")],
    )

    async def fake_call(input: str, target: str) -> str:
        return "ok"

    runner = Runner(pm=pm, call_agent=fake_call, min_score=0.7)
    run = await runner.execute(dataset)
    assert run.results[0].min_score == pytest.approx(0.7)


# ---------------------------------------------------------------------------
# T-0028: concurrency modes
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_runner_sequential_mode():
    from core.plugins import make_manager
    pm = make_manager()
    pm.register(AlwaysPassPlugin())

    order: list[str] = []

    async def fake_call(input: str, target: str) -> str:
        order.append(input)
        return "ok"

    dataset = Dataset(
        name="seq",
        target="http://fake",
        evaluators=[{"name": "x", "mode": "binary"}],
        tests=[EvaTestCase(id=f"t{i}", input=f"in{i}") for i in range(4)],
    )
    runner = Runner(pm=pm, call_agent=fake_call, concurrency="sequential")
    run = await runner.execute(dataset)
    assert run.passed is True
    assert len(run.results) == 4


@pytest.mark.asyncio
async def test_runner_semaphore_mode():
    from core.plugins import make_manager
    pm = make_manager()
    pm.register(AlwaysPassPlugin())

    async def fake_call(input: str, target: str) -> str:
        return "ok"

    dataset = Dataset(
        name="sem",
        target="http://fake",
        evaluators=[{"name": "x", "mode": "binary"}],
        tests=[EvaTestCase(id=f"t{i}", input=f"in{i}") for i in range(6)],
    )
    runner = Runner(pm=pm, call_agent=fake_call, concurrency="semaphore", max_workers=3)
    run = await runner.execute(dataset)
    assert run.passed is True
    assert len(run.results) == 6


@pytest.mark.asyncio
async def test_runner_parallel_mode():
    from core.plugins import make_manager
    pm = make_manager()
    pm.register(AlwaysPassPlugin())

    async def fake_call(input: str, target: str) -> str:
        return "ok"

    dataset = Dataset(
        name="par",
        target="http://fake",
        evaluators=[{"name": "x", "mode": "binary"}],
        tests=[EvaTestCase(id=f"t{i}", input=f"in{i}") for i in range(4)],
    )
    runner = Runner(pm=pm, call_agent=fake_call, concurrency="parallel", max_workers=2)
    run = await runner.execute(dataset)
    assert run.passed is True


@pytest.mark.asyncio
async def test_runner_max_workers_1_is_sequential():
    from core.plugins import make_manager
    pm = make_manager()
    pm.register(AlwaysPassPlugin())

    async def fake_call(input: str, target: str) -> str:
        return "ok"

    dataset = Dataset(
        name="w1",
        target="http://fake",
        evaluators=[{"name": "x", "mode": "binary"}],
        tests=[EvaTestCase(id=f"t{i}", input=f"in{i}") for i in range(3)],
    )
    runner = Runner(pm=pm, call_agent=fake_call, concurrency="semaphore", max_workers=1)
    run = await runner.execute(dataset)
    assert run.passed is True


@pytest.mark.asyncio
async def test_runner_legacy_int_concurrency():
    """Old callers pass concurrency as int — must still work."""
    from core.plugins import make_manager
    pm = make_manager()
    pm.register(AlwaysPassPlugin())

    async def fake_call(input: str, target: str) -> str:
        return "ok"

    runner = Runner(pm=pm, call_agent=fake_call, concurrency=2)
    run = await runner.execute(DATASET)
    assert run.passed is True


# ---------------------------------------------------------------------------
# T-0027: otel_adapter accepted without error
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_runner_accepts_custom_otel_adapter():
    from core.plugins import make_manager
    pm = make_manager()
    pm.register(AlwaysPassPlugin())

    class FakeSpan:
        def __enter__(self): return self
        def __exit__(self, *_): pass

    class FakeOtel:
        def start_span(self, name, **attrs): return FakeSpan()

    async def fake_call(input: str, target: str) -> str:
        return "ok"

    runner = Runner(pm=pm, call_agent=fake_call, otel_adapter=FakeOtel())
    run = await runner.execute(DATASET)
    assert run.passed is True


# ---------------------------------------------------------------------------
# T-0168: tool_events passed into run_eval context
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_runner_passes_tool_events_to_evaluator_context():
    """tool_events key must appear in context passed to run_eval."""
    from core.plugins import make_manager
    from core.events import EventSink

    captured_contexts: list[dict] = []

    class ContextCapturingPlugin(EvaPlugin):
        @EvaSpec.hook_impl
        def run_eval(self, response: str, context: dict) -> Score:
            captured_contexts.append(context)
            return Score(value=1.0)

    pm = make_manager()
    pm.register(ContextCapturingPlugin())

    sink = EventSink()
    sink.emit_tool_call("search", {"query": "test"}, result="some result")

    async def fake_call(input: str, target: str) -> str:
        return "ok"

    dataset = Dataset(
        name="tool_events_test",
        target="http://fake",
        evaluators=[{"name": "x", "mode": "binary"}],
        tests=[EvaTestCase(id="t1", input="hello")],
    )

    runner = Runner(pm=pm, call_agent=fake_call, event_sink=sink)
    await runner.execute(dataset)

    assert len(captured_contexts) == 1
    assert "tool_events" in captured_contexts[0]
    assert isinstance(captured_contexts[0]["tool_events"], list)


# ---------------------------------------------------------------------------
# Concurrency: per-invocation EventSink isolation (regression)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_runner_concurrent_invocations_have_isolated_tool_events():
    """Each concurrent invocation must see ONLY its own tool events.

    Regression test for the shared-EventSink bug: under asyncio.gather
    a single shared sink interleaved events across tests and drain() in
    one task could clear events belonging to another.

    Each test emits exactly one tool event tagged with its own test id
    via the context's per-invocation event_sink (injected by a
    before_eval hook). The evaluator snapshots the tool_events list it
    sees in context. Every snapshot must contain exactly one event whose
    tag matches the owning test.
    """
    from core.plugins import make_manager
    import asyncio as _asyncio

    captured: dict[str, list] = {}

    class TagCapturingPlugin(EvaPlugin):
        @EvaSpec.hook_impl
        def run_eval(self, response: str, context: dict) -> Score:
            captured[context["test_id"]] = list(context.get("tool_events", []))
            return Score(value=1.0)

    class EmittingBeforeEvalPlugin(EvaPlugin):
        @EvaSpec.hook_impl
        def before_eval(self, test_id: str, context: dict) -> None:
            sink = context["event_sink"]
            sink.emit_tool_call(
                "tag_tool", {"owner": test_id}, result=test_id
            )

    pm = make_manager()
    pm.register(TagCapturingPlugin())
    pm.register(EmittingBeforeEvalPlugin())

    async def fake_call_with_yield(test_input: str, target: str) -> str:
        # Force the asyncio scheduler to interleave concurrent tasks
        # between before_eval and run_eval. A shared sink would let
        # events from other in-flight tests leak into this invocation's
        # snapshot before run_eval reads it.
        await _asyncio.sleep(0)
        return f"resp:{test_input}"

    n_tests = 8
    dataset = Dataset(
        name="concurrent_sink_isolation",
        target="http://fake",
        evaluators=[{"name": "tag_eval", "mode": "binary"}],
        tests=[EvaTestCase(id=f"t{i}", input=f"in{i}") for i in range(n_tests)],
    )

    runner = Runner(
        pm=pm,
        call_agent=fake_call_with_yield,
        concurrency="parallel",
        max_workers=n_tests,
    )
    run = await runner.execute(dataset)

    assert run.passed is True
    assert len(captured) == n_tests, (
        f"expected {n_tests} captures, got {len(captured)}: {list(captured)}"
    )
    for test_id, events in captured.items():
        assert len(events) == 1, (
            f"{test_id} saw {len(events)} events; expected exactly 1 "
            f"(shared-sink leak would inflate this count)"
        )
        evt = events[0]
        assert evt.args["owner"] == test_id, (
            f"{test_id} captured an event tagged for {evt.args['owner']!r} — "
            f"events leaked across concurrent invocations"
        )


# ---------------------------------------------------------------------------
# Async run_eval plugin hooks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runner_executes_async_run_eval_plugin_on_running_loop():
    import asyncio as _asyncio
    from core.plugins import make_manager

    caller_loop = _asyncio.get_running_loop()
    seen_loops: list[object] = []

    class AsyncPlugin(EvaPlugin):
        @EvaSpec.hook_impl
        async def run_eval(self, response: str, context: dict) -> Score:
            await _asyncio.sleep(0)
            seen_loops.append(_asyncio.get_running_loop())
            return Score(
                value=1.0 if "ok" in response else 0.0,
                reason="async ok",
                metadata={"evaluator_id": "async_eval"},
            )

    pm = make_manager()
    pm.register(AsyncPlugin())

    async def fake_call(prompt: str, target: str) -> str:
        return "ok response"

    ds = Dataset(
        name="async_hook_suite",
        target="http://fake",
        evaluators=[{"name": "async_eval", "mode": "binary"}],
        tests=[EvaTestCase(id="t1", input="hello")],
    )
    run = await Runner(pm=pm, call_agent=fake_call).execute(ds)

    assert run.passed is True
    assert len(run.results) == 1
    assert run.results[0].evaluator == "async_eval"
    assert run.results[0].score.value == pytest.approx(1.0)
    assert run.results[0].score.reason == "async ok"
    assert seen_loops == [caller_loop]


@pytest.mark.asyncio
async def test_runner_async_plugin_awaits_criteria_judge_directly():
    import json
    from unittest.mock import MagicMock
    from core.evaluators.llm_judge import CriteriaJudgeEvaluator
    from core.plugins import make_manager

    reply = json.dumps(
        {
            "verdicts": [
                {"id": "custom_rule", "reasoning": "Followed rule.", "applicable": True, "score": 0.9}
            ]
        }
    )
    fake_llm = AsyncMock()
    comp = MagicMock()
    comp.content = reply
    fake_llm.complete = AsyncMock(return_value=comp)

    class AsyncCriteriaPlugin(EvaPlugin):
        def __init__(self, llm):
            self._judge = CriteriaJudgeEvaluator(llm_adapter=llm, name="wrapped_criteria")

        @EvaSpec.hook_impl
        async def run_eval(self, response: str, context: dict) -> Score:
            return await self._judge.evaluate(
                prompt=context["test"]["input"],
                response=response,
                metadata=context.get("metadata"),
            )

    pm = make_manager()
    pm.register(AsyncCriteriaPlugin(fake_llm))

    async def fake_call(prompt: str, target: str) -> str:
        return "Paris is in France."

    ds = Dataset(
        name="async_criteria_plugin",
        target="http://fake",
        evaluators=[{"name": "wrapped_criteria", "mode": "threshold", "min_score": 0.7}],
        tests=[
            EvaTestCase(
                id="t1",
                input="Capital of France?",
                metadata={"criteria": [{"id": "custom_rule", "criterion": "Mentions Paris"}]},
            )
        ],
    )
    run = await Runner(pm=pm, call_agent=fake_call).execute(ds)

    assert fake_llm.complete.await_count == 1
    assert run.passed is True
    assert len(run.results) == 1
    res = run.results[0]
    assert res.evaluator == "wrapped_criteria"
    assert res.score.value == pytest.approx(1.0)
    assert [c["id"] for c in res.score.metadata["criteria"]] == ["custom_rule"]


@pytest.mark.asyncio
async def test_runner_mixed_sync_and_async_run_eval_plugins():
    import asyncio as _asyncio
    from core.plugins import make_manager

    class SyncPlugin(EvaPlugin):
        @EvaSpec.hook_impl
        def run_eval(self, response: str, context: dict) -> Score:
            return Score(value=1.0, reason="sync", metadata={"evaluator_id": "sync_check"})

    class AsyncPlugin(EvaPlugin):
        @EvaSpec.hook_impl
        async def run_eval(self, response: str, context: dict) -> Score:
            await _asyncio.sleep(0)
            return Score(value=0.8, reason="async", metadata={"evaluator_id": "async_check"})

    pm = make_manager()
    pm.register(SyncPlugin())
    pm.register(AsyncPlugin())

    async def fake_call(prompt: str, target: str) -> str:
        return "ok"

    ds = Dataset(
        name="mixed_plugins",
        target="http://fake",
        evaluators=[
            {"name": "sync_check", "mode": "binary"},
            {"name": "async_check", "mode": "threshold", "min_score": 0.75},
        ],
        tests=[EvaTestCase(id="t1", input="hi")],
    )
    run = await Runner(pm=pm, call_agent=fake_call).execute(ds)

    assert run.passed is True
    by_name = {r.evaluator: r for r in run.results}
    assert set(by_name.keys()) == {"sync_check", "async_check"}
    assert by_name["sync_check"].score.value == pytest.approx(1.0)
    assert by_name["async_check"].score.value == pytest.approx(0.8)
    assert by_name["async_check"].passed is True
