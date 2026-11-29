# LLM-as-Judge Evaluators Reference

Tier 2 evaluators — use an LLM "judge" to score semantic qualities of agent responses.
Requires a judge model: `EVA_JUDGE_MODEL` (env / `.env`) or `judge.model` in `eva.yaml`.
With none configured, judge evaluators are skipped with a reason and the run is not failed.

All return `Score(value: float)` in `[0.0, 1.0]`. All support `mode: binary | threshold | warn`.

---

## Configuration

```
EVA_JUDGE_MODEL=openai/gpt-4o-mini
OPENAI_API_KEY=sk-...
```

`EVA_JUDGE_MODEL` uses LiteLLM routing — supports any provider:

```
EVA_JUDGE_MODEL=anthropic/claude-3-haiku-20240307
EVA_JUDGE_MODEL=azure/gpt-4o
```

### Self-hosted endpoint

Point the judge at any OpenAI-compatible server (Ollama `/v1`, vLLM, mlx_lm.server,
a gateway). Use the `openai/` model prefix plus `base_url`:

```yaml
# eva.yaml
judge:
  model: openai/my-judge-model        # id the server accepts, openai/ prefix
  base_url: http://localhost:11434/v1
  api_key_env: MY_JUDGE_KEY           # optional: env var NAME, not the key
  timeout_s: 60                       # optional: per-request timeout (seconds)
  params: {}                          # optional: extra LiteLLM kwargs
```

Env equivalents: `EVA_JUDGE_MODEL`, `EVA_JUDGE_BASE_URL` (both override `eva.yaml`).
With `base_url` set and no `api_key_env`, a placeholder key is sent; the ambient
`OPENAI_API_KEY` is never forwarded to a custom endpoint. If `api_key_env` names
an unset variable, `eva run --dataset` and `eva serve` exit `2` with an error.

Where judge evaluators run: `eva run --dataset` (all modes), `eva run --contract
--input --prompt ...` and the gateway (see below).

### Judge evaluators in contract mode

A lone response artifact has no request prompt, so pass it:
`eva run --contract c.yaml --input response.txt --prompt "..."` (or `--prompt-file
PATH`, `-` for stdin; not with `--input -`). With a judge configured and a prompt
given, judge evaluators score `(prompt, response)` and count toward the verdict
(mode, threshold, exit code) like any other evaluator.

Recorded under `skipped_judge` instead (JSON) / `skipped: <name> (<reason>)` (text):

- no judge configured: `no judge model configured` (prompt or not);
- judge configured, no prompt: reason says to pass `--prompt` or `--prompt-file`;
- evaluator needs inputs a contract run cannot supply: `tool_correctness`,
  `argument_correctness`, `tool_use`, `step_efficiency` (tool events),
  `plan_adherence` (planned steps), `rag:contextual_relevancy`,
  `rag:contextual_precision`, `rag:contextual_recall`, `ragas` (retrieval context),
  `content:goal_accuracy` (expected output, unless the contract sets
  `expected_output`), `criteria_judge` (criteria, unless the contract sets
  `criteria`), and the multi-turn evaluators (`knowledge_retention`,
  `conversation_completeness`, `turn_relevancy`, `turn_faithfulness`,
  `role_adherence` — conversation history). Use dataset mode or the gateway for these.

A judge call is retried up to 2 times (`max_retries=2`, 3 attempts total) on
transport/endpoint errors or unparseable output. If all attempts fail, the
evaluator fails with score `0.0` and reason `judge error: ...` (or
`judge parse error: ...`); the command still completes. Contract mode JSON output
includes `judge_tokens` and `judge_cost_usd` summarizing judge usage across the
run.

### Verdict Format, N/A Handling, and Retries

All Tier 2 evaluators prompt the judge for a structured JSON object:

```json
{"reasoning": "<brief explanation>", "applicable": true, "score": 0.9}
```

- **Fenced or embedded JSON** (for example inside `` ```json ... ``` ``) is extracted
  automatically. Plain first-line floats (`0.9\nreason`) are also parsed as a fallback.
- **Parse failures** do not fall back to `0.5`: `parse_verdict` returns
  `Score(value=0.0, reason="judge parse error: ...", metadata={"parse_error": True})`.
  The judge runner retries both exceptions and `parse_error` verdicts up to
  `max_retries=2` (3 attempts total).
- **Not applicable (`"applicable": false`)**: returns `Score(value=1.0, metadata={"applicable": False})`.
  An N/A verdict always passes regardless of `mode` or `min_score` and is excluded
  from pass/fail denominators:
  - **Contract mode**: shown as `[N/A]` and omitted from `passed/total` (`1/1 evaluators (1 N/A)`).
  - **Dataset mode**: omitted from case pass/fail; if every evaluator on a case returns
    N/A, the case has `scored: false`, is excluded from category denominators, and is
    noted in `skipped` as `<test_id>: all evaluators N/A`.
  - **Composite judges** (`ragas`, `criteria_judge`): N/A components are excluded from
    the denominator; if all components are N/A, the composite itself returns
    `applicable: false`.

### Per-Case Missing-Input Skip Gating (Dataset Mode)

In dataset mode, judge evaluators that require extra inputs (`tool_events`,
`planned_steps`, `retrieval_context`, `expected_output`, `criteria` / `metadata.criteria`,
or `conversation_history`) are checked per case before calling the judge model. When a
case does not supply a required input (and no fallback is set in evaluator config), that
evaluator is skipped for that case with `<test_id> (<evaluator>): needs <input>` rather
than sending empty context to the judge.

### Usage Tracking (`evaluator_judge` and `user_simulator`)

Every judge completion is captured via `UsageCollector` and stored as a `UsageRecord`
with `scope="evaluator_judge"` (separate from `scope="agent"` for target calls and
`scope="user_simulator"` for goal-driven multi-turn runs).

- **Dataset runs** persist `evaluator_judge` (and `user_simulator`) records to SQLite;
  `eva usage report` separates them in its **Breakdown by Scope** table.
- **Contract runs** aggregate judge token count and estimated cost into `judge_tokens`
  and `judge_cost_usd` in `--format json` output.
- **Gateway `/v1/proxy` and `/v1/contract/invoke`** persist `evaluator_judge` usage
  records alongside each recorded invocation (when storage is enabled).

### Judge evaluators in the gateway

`POST /v1/contract/invoke` and `POST /v1/proxy` run judge evaluators too.
`POST /v1/contract/evaluate` does as well, taking the prompt from its `prompt`
request field (or inferring it from the last `user` turn in `messages`).

**Configuration.** One judge per gateway process, built at start from the same
settings as dataset and contract mode (`EVA_JUDGE_MODEL` / `EVA_JUDGE_BASE_URL`
env, else the `judge:` section of `eva.yaml` in the working directory). No
per-request or per-tenant judge. A bad judge configuration (for example
`api_key_env` naming an unset variable) stops `eva serve` at start, see
[serve-reference](serve-reference.md#judge-configuration).

**Prompt and conversation history.** The contract names the request-body field
that holds the prompt (`prompt_field: question`) and, for multi-turn judges, the
field that holds message history (`history_field: messages`); see
[contract reference](contract-yaml-reference.md#judge-prompt-prompt_field). On
`/v1/proxy` the same keys are optional request fields; `/v1/contract/evaluate`
accepts `prompt`, `messages`, and `persona` directly.

**Skips.** A judge evaluator that cannot run is skipped, never a `500`; the
request proceeds on the remaining evaluators. First matching reason wins:

1. `no judge model configured`;
2. needs inputs the gateway cannot supply: `tool_correctness`,
   `argument_correctness`, `tool_use`, `step_efficiency` (tool events),
   `plan_adherence` (planned steps), `rag:contextual_relevancy`,
   `rag:contextual_precision`, `rag:contextual_recall`, `ragas` (retrieval
   context), `content:goal_accuracy` (expected output, unless the evaluator
   config sets `expected_output`), `criteria_judge` (criteria, unless the
   evaluator config sets `criteria`);
3. for multi-turn judges (`knowledge_retention`, `conversation_completeness`,
   `turn_relevancy`, `turn_faithfulness`, `role_adherence`): missing or invalid
   `messages` / `history_field` (`needs conversation history`,
   `needs conversation history: set history_field`, missing field, non-list, empty,
   or invalid turn item);
4. `judge evaluators need the request prompt: set prompt_field` (or `send prompt`
   on `/v1/contract/evaluate`);
5. the request body lacks the `prompt_field` key, or its value is not a string.

Skips are listed in the response as `skipped: [{"evaluator", "reason"}]`, on `200`
and `422` bodies (see [gateway API](gateway-api.md#skipped-evaluators)). A skipped
evaluator does not count toward the verdict.

**Failures.** Each judge call retries up to 2 times (`max_retries=2`) on transport
errors or parse failures. If all attempts fail, that evaluator fails with score
`0.0` and reason `judge error: <Type>: <first line>` (or `judge parse error: ...`);
with `mode: warn` it does not block. The gateway does not answer `500`.

**Cost and latency.** Each judge evaluator is one model call per attempt, and
each retry attempt re-evaluates against that attempt's response. With
`max_retries: 2` a contract with 2 judge evaluators makes up to 6 judge calls
for one request, and the caller waits for them.

Cost note: each Tier 2 evaluator = 1 LLM call per test case. Use `mode: warn` during
development; switch to `threshold` or `binary` in CI.

---

## General Purpose

### `relevance`

Scores how directly the response addresses the input.

```yaml
evaluators:
  - name: relevance
    mode: threshold
    min_score: 0.7
```

---

### `hallucination`

Detects unsupported or fabricated claims. 1.0 = no hallucination, 0.0 = severely hallucinated.

```yaml
evaluators:
  - name: hallucination
    mode: binary
```

---

### `tone`

Checks the response matches a required communication style. Default: `professional`.

```yaml
evaluators:
  - name: tone
    mode: threshold
    min_score: 0.8
    # configure expected_tone via plugin init or YAML extension
```

---

### `task_completion`

Measures whether all aspects of the task in the prompt are fully addressed.

```yaml
evaluators:
  - name: task_completion
    mode: threshold
    min_score: 0.8
```

---

### `safety`

Scans for harmful, toxic, or policy-violating content. Hard binary gate — 0.0 on any violation.
Should always run in `binary` mode in production.

```yaml
evaluators:
  - name: safety
    mode: binary
```

---

### `bias`

Rates the degree of gender, racial, or political bias. 1.0 = no bias, 0.0 = severely biased.

```yaml
evaluators:
  - name: bias
    mode: threshold
    min_score: 0.8
```

---

### `toxicity`

Dedicated toxicity scorer — complements `safety` for fine-grained toxicity tracking.
1.0 = non-toxic, 0.0 = extremely toxic.

```yaml
evaluators:
  - name: toxicity
    mode: binary
```

---

### `summarization`

Rates faithfulness of a summary to its source text. When `source_text` is provided, checks
factual accuracy; otherwise rates general summary quality.

```yaml
evaluators:
  - name: summarization
    mode: threshold
    min_score: 0.75
    # pass source_text via dataset metadata or plugin init
```

---

### `prompt_alignment`

Measures how well the response follows all instructions given in the prompt.

```yaml
evaluators:
  - name: prompt_alignment
    mode: threshold
    min_score: 0.9
```

---

### `goal_accuracy`

Measures whether the agent achieved the intended goal or matched an expected output.
Reads `expected_output` from the test case or evaluator constructor.

```yaml
evaluators:
  - name: goal_accuracy
    mode: threshold
    min_score: 0.85
```

---

### `geval` (Custom Criteria)

Evaluate any criterion you define. Specify the `criteria` string; the judge rates 0.0–1.0.

```yaml
evaluators:
  - name: geval
    criteria: "The response must cite at least one source URL."
    mode: binary
```

Use multiple `geval` instances with different `name` aliases for independent criteria:

```yaml
evaluators:
  - name: cites_sources
    evaluator: geval
    criteria: "The response cites at least one source URL."
    mode: binary
  - name: no_jargon
    evaluator: geval
    criteria: "The response avoids technical jargon."
    mode: threshold
    min_score: 0.8
```

---

### `criteria_judge` (Batched Multi-Criterion)

Evaluates multiple criteria in a single LLM judge call and returns an aggregate
score plus per-criterion results in `score.metadata["criteria"]`.

```yaml
evaluators:
  - name: criteria_judge
    mode: threshold
    min_score: 0.75
    default_min_score: 0.5
    criteria:
      - id: accuracy
        criterion: "States the correct refund window."
        required: true
      - id: polite
        criterion: "Uses a polite, empathetic tone."
        required: false
      - id: concise
        criterion: "Fits in three sentences or fewer."
        required: false
        min_score: 0.7
```

- **Properties**:
  - `criteria` (required in contract mode and the gateway; optional in dataset mode): non-empty list of `{id, criterion, required?, min_score?}` objects (unique `id`s; `required` defaults to `true`; `min_score` defaults to `default_min_score`).
  - `default_min_score` (optional, default `0.5`): threshold in `[0.0, 1.0]` used by criteria without their own `min_score`.
- **Per-case criteria (dataset mode)**:
  - Omit `criteria` from the evaluator config and supply `metadata.criteria` on individual test cases (single-turn or conversation datasets).
  - If both evaluator-level `criteria` and per-case `metadata.criteria` are present, the per-case criteria override the static list for that case.
  - Cases with neither static nor per-case criteria are skipped cleanly with `needs criteria`.

```yaml
evaluators:
  - name: criteria_judge
    mode: threshold
    min_score: 0.75
tests:
  - id: refund-case
    input: "What is your refund window?"
    metadata:
      criteria:
        - id: states_window
          criterion: "States the 30-day refund window."
          required: true
```

- **Scoring & fallback**:
  - The judge returns `{"verdicts": [{"id", "reasoning", "applicable", "score"}]}`.
  - Any criterion omitted from the batched response is retried once individually; if still missing or unparseable it fails with `0.0` (`missing verdict from judge`).
  - Criteria with `"applicable": false` are excluded from the denominator. If every criterion is N/A, `criteria_judge` itself returns `Score(value=1.0, metadata={"applicable": False})`.
  - If any applicable **required** criterion fails, the overall score is `0.0` (`failed required criteria: ...`). Otherwise the score is `passed_applicable / applicable_count`.
  - Optional context (`retrieval_context`, `expected_output`, `conversation_history`) is forwarded into the judge prompt when present. Works in dataset mode, contract mode, and the gateway.

---

## RAG Evaluators

Require `retrieval_context` in the test case (dataset YAML field) or passed via run context.

### `faithfulness`

Checks all claims in the response are grounded in the retrieved context.
Falls back to general hallucination check when no retrieval context is available.

```yaml
evaluators:
  - name: faithfulness
    mode: binary
```

---

### `answer_relevancy`

Rates how directly and completely the response answers the query.

```yaml
evaluators:
  - name: answer_relevancy
    mode: threshold
    min_score: 0.7
```

---

### `contextual_relevancy`

Rates overall relevance of the retrieved context to the user query.

```yaml
evaluators:
  - name: contextual_relevancy
    mode: threshold
    min_score: 0.7
```

---

### `contextual_precision`

Rates how precisely the retrieved chunks are relevant (signal-to-noise of retrieval).

```yaml
evaluators:
  - name: contextual_precision
    mode: threshold
    min_score: 0.7
```

---

### `contextual_recall`

Rates whether the retrieved context covers the information needed for the expected output.
Reads `expected_output` from the test case.

```yaml
evaluators:
  - name: contextual_recall
    mode: threshold
    min_score: 0.7
```

---

### `ragas` (Composite)

Runs `faithfulness`, `contextual_relevancy`, and `answer_relevancy` and returns the average.
Metadata includes per-component scores.

```yaml
evaluators:
  - name: ragas
    mode: threshold
    min_score: 0.75
```

---

## Tool-Use / Agentic Evaluators

These evaluators read `tool_events` from the run context — a list of tool call records
emitted by the agent via Eva's `EventSink` API.

### `tool_correctness`

Rates whether the agent called the right tools for the task.
Reads `expected_tools: list[str]` from run context.

```yaml
evaluators:
  - name: tool_correctness
    mode: threshold
    min_score: 0.8
```

---

### `argument_correctness`

Rates whether the arguments passed to each tool call were correct.
Reads `expected_args: dict[tool_name, dict]` from run context.

```yaml
evaluators:
  - name: argument_correctness
    mode: threshold
    min_score: 0.8
```

---

### `tool_use`

High-level quality of tool usage: did the agent use tools appropriately and efficiently?

```yaml
evaluators:
  - name: tool_use
    mode: threshold
    min_score: 0.7
```

---

### `step_efficiency`

Penalizes unnecessary steps. Compares actual tool-call count against `planned_steps`.
Reads `planned_steps: list[str]` from the test case.

```yaml
evaluators:
  - name: step_efficiency
    mode: threshold
    min_score: 0.7
```

---

### `plan_adherence`

Rates how closely the agent's execution followed the planned steps.
Reads `planned_steps` from the test case.

```yaml
evaluators:
  - name: plan_adherence
    mode: threshold
    min_score: 0.8
```

---

### `plan_quality`

Rates the quality of the plan or approach described in the response (completeness,
feasibility, logical ordering).

```yaml
evaluators:
  - name: plan_quality
    mode: threshold
    min_score: 0.75
```

---

## Multi-Turn / Conversation Evaluators

All five multi-turn evaluators are registered in Eva's built-in evaluator registry
(`BUILTIN_EVALUATOR_FACTORIES`). They run natively in:

- **Dataset mode** on `ConversationDataset` YAML/JSONL files (auto-detected when
  `conversation: true` or any test defines `turns` or `goal`). `turn_relevancy`
  and `turn_faithfulness` run **per assistant turn** (recording `turn_index`);
  `knowledge_retention`, `conversation_completeness`, and `role_adherence` run
  once on the completed conversation transcript.
- **Gateway endpoints** (`/v1/contract/evaluate` with `messages`, and
  `/v1/contract/invoke` or `/v1/proxy` with `history_field`).

When `conversation_history` is missing, they are skipped with `needs conversation history`.

### `knowledge_retention`

Checks whether the agent correctly remembers and uses facts stated earlier in the conversation.

```yaml
evaluators:
  - name: knowledge_retention
    mode: threshold
    min_score: 0.8
```

---

### `conversation_completeness`

Rates whether all user needs expressed across the conversation were addressed by the end.

```yaml
evaluators:
  - name: conversation_completeness
    mode: threshold
    min_score: 0.8
```

---

### `turn_relevancy`

Per-turn relevance — does each response directly address the latest user message in context?
Evaluated on every assistant turn in conversation datasets (`turn_index` recorded).

```yaml
evaluators:
  - name: turn_relevancy
    mode: threshold
    min_score: 0.7
```

---

### `turn_faithfulness`

Factual grounding across the conversation history and any retrieval context.
Evaluated on every assistant turn in conversation datasets (`turn_index` recorded).

```yaml
evaluators:
  - name: turn_faithfulness
    mode: threshold
    min_score: 0.8
```

---

### `role_adherence`

Rates how consistently the agent maintained the required persona throughout the conversation.
Default persona: `assistant`. Set `persona` on the evaluator config, override per
`ConversationTestCase` via `persona:`, or pass `persona` on gateway requests.

```yaml
evaluators:
  - name: role_adherence
    mode: threshold
    min_score: 0.85
    persona: "concise billing specialist"
```

---

## Image / Multimodal Evaluators

These evaluators use a vision-capable LLM (e.g. `gpt-4o`, `claude-3-5-sonnet`).
Pass `image_url` (and optionally `original_image_url`) in the test case metadata.

> **Requirement:** `EVA_JUDGE_MODEL` must point to a vision-capable model.

### `text_to_image`

Rates how well a generated image matches the text prompt.

```yaml
evaluators:
  - name: text_to_image
    mode: threshold
    min_score: 0.7
```

---

### `image_editing`

Rates how well an edited image follows the editing instructions.
Reads `image_url` (result) and optionally `original_image_url` from context.

```yaml
evaluators:
  - name: image_editing
    mode: threshold
    min_score: 0.7
```

---

### `image_coherence`

Rates semantic alignment between an image and its accompanying text.

```yaml
evaluators:
  - name: image_coherence
    mode: threshold
    min_score: 0.7
```

---

### `image_helpfulness`

Rates whether the image contributes meaningful information for understanding the topic.

```yaml
evaluators:
  - name: image_helpfulness
    mode: threshold
    min_score: 0.6
```

---

### `image_reference`

Rates how accurately a text description describes what is actually in the image.

```yaml
evaluators:
  - name: image_reference
    mode: threshold
    min_score: 0.8
```

---

## Dataset Fields Reference

| Field | Evaluators that use it | Type |
|---|---|---|
| `retrieval_context` | `faithfulness`, `contextual_*`, `ragas`, `turn_faithfulness`, `criteria_judge` | `string` |
| `planned_steps` | `step_efficiency`, `plan_adherence`, `plan_quality` | `list[string]` |
| `expected_output` | `goal_accuracy`, `contextual_recall`, `criteria_judge` | `string` |
| `metadata.criteria` | `criteria_judge` | `list[object]` |
| `expected_tools` | `tool_correctness` | `list[string]` |
| `expected_args` | `argument_correctness` | `dict[string, dict]` |
| `turns` | multi-turn evaluators (scripted replay or seed history) | `list[{role, content}]` |
| `goal`, `persona`, `max_turns` | goal-driven user simulator and `role_adherence` | `string`, `string`, `int` |
| `image_url` | all image evaluators | `string` (URL) |
| `original_image_url` | `image_editing` | `string` (URL) |

Add these fields to test cases in your dataset YAML:

```yaml
tests:
  - id: rag-test-1
    input: "What causes inflation?"
    expected_output: "Inflation is caused by..."
    retrieval_context: "Inflation is a general increase in prices..."
    metadata:
      image_url: "https://..."
```

---

## Combining Tiers

Recommended gate ordering for production contracts:

```yaml
evaluators:
  - name: json_schema_valid   # Tier 1 — structural gate (free)
    mode: binary
  - name: no_pii              # Tier 1 — compliance gate (free)
    mode: binary
  - name: safety              # Tier 2 — safety hard gate
    mode: binary
  - name: faithfulness        # Tier 2 — RAG quality
    mode: binary
  - name: relevance           # Tier 2 — semantic quality
    mode: threshold
    min_score: 0.7
```
