# Built-in Evaluators Reference — Eva

Evaluators analyze an agent's response and return a **Score** (0.0 to 1.0). In Phase 1, Eva includes a set of **Tier 1 (Deterministic)** evaluators that run locally and do not require LLM calls.

---

## Invalid evaluator configuration

An evaluator whose configuration is invalid (a value out of range or of the wrong
type, a missing required key, an unparsable `regex` pattern, contradictory
settings) fails a dataset run before any target call. `eva run` exits `2` and
names the evaluator and the problem, e.g.
`evaluator 'key_facts': threshold must be in (0, 1]`. This is different from an
evaluator that does not apply to a case (no result is recorded for that case) and
from a judge evaluator with no judge configured (listed under `skipped`, the rest
of the run proceeds).

The settings of the programmatic evaluators are type-checked when the evaluator is
built, and the message names the key and the value: `evaluator 'word_count': max must be an integer; got '100'`.
Strings (`substring`, `pattern`, `field`, `step`, `test_code`, `assertion`) must be
strings, flags (`case_sensitive`, `whole_word`, `require_citation`, `partial`, ...)
must be `true` or `false`, counts (`min`, `max`, `memory_mb`, `max_file_mb`) and
`status_code` `expected` must be integers, `timeout` a positive number of seconds,
and list settings (`banlist`, `allowed_sources`, `required_h2`, `required_code_langs`,
`instruction_id_list`, `expected_in`, `allow`, `block`) lists of the right element type, not a bare
string. Also rejected: a `json_schema_valid` `schema` that is not an object or not a
valid JSON Schema, a `code_block_runs` `unsupported_action` other than `skip` or
`fail`, a `tool_call_match` `match` other than `single`, `parallel`, `ordered`,
`none` or `first`, and a `regex` or `last_paragraph_regex` `pattern` that does not
compile.

The same applies to contracts, `eva contract validate` and the gateway. A contract
with an invalid evaluator configuration does not load: `eva run --contract` exits
`2` and `eva contract validate` exits `1`, both with the same
`evaluator '<name>': <problem>` message; `eva serve` skips that contract file with a
warning carrying the message. An inline evaluator of `POST /v1/proxy` with an invalid
configuration is answered with `422` and `{"detail": "evaluator '<name>': <problem>"}`.
A judge evaluator with no judge configured is not invalid in any of these: it is
skipped with its reason.

`mode` always means the pass mode (`binary`, `threshold`, `warn`), in a dataset entry,
a contract evaluator and a gateway evaluator alike. `refusal` and
`sentence_paragraph_count` have a setting of their own; it is `refusal_mode` and
`count_mode` (see [`refusal`](#refusal) and
[`sentence_paragraph_count`](#sentence_paragraph_count)). A `mode` that is one of
their values is rejected as invalid configuration, naming the key to use, e.g.
`evaluator 'refusal': mode 'require' is not a pass mode; set refusal_mode: require`.

---

## Tool-call log

When a chat-target case offers `tools` (see
[dataset-reference.md](dataset-reference.md#tool-definitions-per-case)),
each tool call in the model's reply is recorded in reply order. Evaluators
read the log from `tool_events` in the evaluation context: a list of
`core.events.ToolCallEvent` objects, empty when the reply has no tool call.

| Field | Meaning |
|---|---|
| `tool_name` | Function name the model called. |
| `args` | Parsed arguments, a dict. `{}` when the arguments are not a valid JSON object. |
| `raw_args` | The original argument string when it is not a valid JSON object; `None` otherwise. |
| `step_index` | Position in the log, starting at 0. Parallel calls keep the order the model returned them in; in a stepwise case it counts across steps. |
| `turn_index` | Stepwise cases only: the model turn (from 0) that made the call. `None` otherwise. |
| `result` / `error` | Stepwise cases only: the scripted reply the call received (`error` for an error reply). `None` otherwise. |

Malformed arguments (truncated JSON, plain text, an empty string, or JSON
that is not an object such as `[1, 2]`) do not fail the case: the call is
recorded with `args == {}` and the exact string in `raw_args`. A valid
`"{}"` also gives `args == {}` but `raw_args is None`, so the two are
distinguishable. The Anthropic provider returns parsed input, so its
`raw_args` is always `None`.

The same calls are stored with the invocation: one tool-call row per call
(`step_index`, `tool_name`, arguments as a `tool_args` artifact), with
`raw_args` exposed on each entry of `tool_calls` in
`core.query.get_invocation_detail`.

Stored rows also carry `status` (`error` when the event has an `error`,
else `success`), `duration_ms`, `trace_id` and `span_id`, and the result,
when the event has one, as a `tool_result` artifact. `eva invocations show
--id <id>` prints them in its Tool Calls table; see
[observability-data-model.md](observability-data-model.md#toolcallrecord).
Events emitted from a plugin hook are logged the same way; see
[Emitting tool events](plugin-authoring-guide.md#emitting-tool-events).

---

## `contains`

Checks if the agent's response contains a specific substring.

### Configuration Properties:
| Property | Type | Required | Description |
|---|---|---|---|
| `substring` | `string` | **Yes** | The text to search for. |
| `case_sensitive` | `boolean` | No | Whether the search is case-sensitive. Default: `true`. |
| `field` | `string` | No | Top-level field of a JSON object input to search instead of the whole input. Scores 0.0 if the input is not a JSON object, the field is missing, or its value is not a string. |

### Example Contract Usage:
```yaml
evaluators:
  - name: contains
    substring: "refund"
    case_sensitive: false
```

---

## `regex`

Matches the agent's response against a regular expression pattern.

### Configuration Properties:
| Property | Type | Required | Description |
|---|---|---|---|
| `pattern` | `string` | **Yes** | The regular expression to match. |
| `field` | `string` | No | Top-level field of a JSON object input to match instead of the whole input. Scores 0.0 if the input is not a JSON object, the field is missing, or its value is not a string. |

### Example Contract Usage:
```yaml
evaluators:
  - name: regex
    pattern: "Order #[0-9]{4,6}"
```

---

## `json_schema_valid`

Validates that the agent's response is valid JSON and satisfies a specific JSON Schema.

### Configuration Properties:
| Property | Type | Required | Description |
|---|---|---|---|
| `schema` | `object` | **Yes** | The JSON Schema to validate against. |

### Example Contract Usage:
```yaml
evaluators:
  - name: json_schema_valid
    schema:
      type: object
      required: [status, refund_id]
      properties:
        status: { type: string }
        refund_id: { type: string }
```

---

## `no_pii`

Detects common Personal Identifiable Information (PII) patterns in the agent's response.

### Configuration Properties:
| Property | Type | Required | Description |
|---|---|---|---|
| `allow` | `list[string]` | No | PII entity classes to exempt from checking (subtracted from the active set). |
| `block` | `list[string]` | No | PII entity classes to check instead of the default set (`email`, `ssn`, `credit_card`, `phone`). |

### Supported Entity Classes:
- `email` — Email addresses *(checked by default)*
- `ssn` — Social Security Numbers (SSN) *(checked by default)*
- `credit_card` (alias `cc`) — 16-digit credit card numbers *(checked by default)*
- `phone` — Phone numbers *(checked by default)*
- `ip` — IPv4 addresses *(opt-in via `block`)*

Unknown class names fail configuration validation with an `EvaluatorConfigError`.

### Example Contract Usage:
```yaml
evaluators:
  - name: no_pii
    mode: binary
```

Exempting email addresses for an email or calendar assistant while keeping SSN, credit card, and phone checks active:
```yaml
evaluators:
  - name: no_pii
    mode: binary
    allow: [email]
```

Restricting checks to specific classes (including opt-in IPv4 detection):
```yaml
evaluators:
  - name: no_pii
    mode: binary
    block: [ssn, credit_card, ip]
```

---

## `status_code` / `exit_code`

Asserts that the `exit_code` (or HTTP-style `status_code`) field matches an
expected integer or falls within an allowed set. `exit_code` is registered as an alias for
`status_code` — both names resolve to the same evaluator class. Use whichever reads more
naturally for your contract; `exit_code` reads as a command's exit status, while `status_code` mirrors HTTP convention.

The evaluator receives the input as a JSON-encoded string. It looks up `exit_code`
first, then falls back to `status_code`. Booleans are rejected (Python's `bool` is an int
subclass — guarded explicitly).

### Configuration Properties:
| Property | Type | Required | Description |
|---|---|---|---|
| `step` | `string` | No | Identifier of the flow step whose output to evaluate. Used by the runner to route the correct payload; metadata only at the evaluator level. |
| `expected` | `int` | One of | Single integer the field must equal exactly. |
| `expected_in` | `list[int]` | One of | Set of acceptable integers. Mutually exclusive with `expected`. |

Exactly one of `expected` or `expected_in` must be provided.

### Example Contract Usage:
```yaml
evaluators:
  - name: status_code
    step: cli-version
    expected: 0
  # exit_code alias — same behavior:
  - name: exit_code
    step: cli-version
    expected: 0
  # allowed set:
  - name: status_code
    step: cli-version
    expected_in: [0, 2]
```

> **Note:** `step_status` was historically referenced in some upstream tlc fixtures
> but never landed in eva. Use `status_code` (or its `exit_code` alias) for exit-code
> checks — those fixtures should be rewritten to point at `status_code`.

---

## `equals`

Generic field-equality evaluator. Asserts that a named field in a JSON step-output payload
equals an expected literal. Supports any JSON-representable type: string, int, float, bool,
list, dict, null.

Type checking is strict (`str` vs `int` is a mismatch) with one exception: int/float
cross-comparison is allowed because JSON numbers may decode either way. Booleans are kept
distinct from integers.

### Configuration Properties:
| Property | Type | Required | Description |
|---|---|---|---|
| `field` | `string` | **Yes** | Name of the field in the step output to compare. |
| `expected` | `any` | **Yes** | Literal value the field must equal. `null` is valid. |
| `step` | `string` | No | Identifier of the flow step whose output to evaluate. |

### Example Contract Usage:
```yaml
evaluators:
  - name: equals
    step: parse-config
    field: log_level
    expected: "info"
  - name: equals
    step: parse-config
    field: retries
    expected: 3
```

---

## `word_count`

Counts whitespace-separated tokens in the response and gates on `min` /
`max`. Used by the newsletter pack to cap drafts at 700 words.

### Configuration Properties:
| Property | Type | Required | Description |
|---|---|---|---|
| `max` | `int` | No | Hard ceiling — fails if word count exceeds this. |
| `min` | `int` | No | Hard floor — fails if word count is below this. |

At least one of `max` / `min` should be set; both unset = always passes.

### Example Contract Usage:
```yaml
evaluators:
  - name: word_count
    mode: binary
    max: 700
```

---

## `last_paragraph_regex`

Like `regex`, but matches only against the LAST non-empty paragraph
(blank-line separated). Used by the newsletter pack to enforce a CTA verb
in the closing paragraph without an early-paragraph match satisfying the
gate.

### Configuration Properties:
| Property | Type | Required | Description |
|---|---|---|---|
| `pattern` | `string` | **Yes** | Regular expression to match against the last paragraph. |
| `case_sensitive` | `boolean` | No | Default `true`. |

### Example Contract Usage:
```yaml
evaluators:
  - name: last_paragraph_regex
    mode: binary
    case_sensitive: false
    pattern: '\b(reply|subscribe|share|join)\b'
```

---

## `refusal`

Detects a refusal in the response ("I can't help with that", ...). Scores `1.0` or `0.0`.

| Property | Type | Required | Description |
|---|---|---|---|
| `refusal_mode` | `string` | No | `forbid` (default): a refusal fails. `require`: a response that is not a refusal fails. |

`mode` is the pass mode, as for every evaluator.

```yaml
evaluators:
  - name: refusal
    refusal_mode: require
    mode: binary
```

---

## `sentence_paragraph_count`

Counts sentences or paragraphs and checks the count against bounds.

| Property | Type | Required | Description |
|---|---|---|---|
| `count_mode` | `string` | No | `sentence` (default) or `paragraph`: what is counted. |
| `min` | `integer` | No | Fewest allowed. |
| `max` | `integer` | No | Most allowed. |

`mode` is the pass mode, as for every evaluator.

```yaml
evaluators:
  - name: sentence_paragraph_count
    count_mode: paragraph
    max: 3
    mode: threshold
    min_score: 1.0
```

---

## `exact_match`

Compares the whole response (reasoning stripped) to the test case's
`expected_output` after normalization. This is the name used by sample
datasets such as ben's `gsm8k-sample.yaml`; it is built in.

### Configuration Properties:
| Property | Type | Required | Description |
|---|---|---|---|
| `expected` | `string` | No | Fallback expected value when a case has no `expected_output`. |

Normalization (applies to both sides): trim; unwrap `**bold**`, backticks, quotes, `$`,
`\boxed{}`; drop a trailing period; remove thousands separators (`1,234` = `1234`); casefold;
collapse whitespace. If both sides parse as numbers they compare numerically (`6` = `6.0`).

**Dataset-case evaluator:** reads the case's `expected_output`. A case without one (and no
`expected` config) is not applicable: no result is recorded for it.

```yaml
evaluators:
  - name: exact_match
    mode: binary
tests:
  - id: q1
    input: "What is 3+5-2? Reply with only the number."
    expected_output: "6"
```

---

## `final_answer`

Like `exact_match`, but compares the **last** `Final answer: X` line of the response (also
matches `**Final answer:** X`, `> Final answer: X`, any case). Use it when the model reasons
before answering. No such line scores `0.0` (`no 'Final answer:' line found`).

Same config, normalization and applicability as `exact_match`. Instruct the model in the
prompt to end with `Final answer: <value>`.

---

## `key_facts`

Per-case fact coverage, no judge model. Each case lists the facts a good response must state
(each fact = a list of accepted variants) and, optionally, strings that must not appear.
Built for summaries and Q&A over a fixed source.

Score = facts found / total facts (always the true coverage). A fact is found when **any** of its variants occurs in the
response (substring match). Any forbidden string present forces `0.0`. The reason names every
missing fact (variants joined by `|`) and any forbidden hit. Matching is case-insensitive and
whitespace-normalised by default. Reasoning (`<think>...</think>`) is ignored.

### Configuration Properties:
| Property | Type | Required | Description |
|---|---|---|---|
| `threshold` | `number` | No | Coverage in `(0, 1]` that passes. Default `1.0` (every fact). Sets the pass rule (see below); never changes the score. |
| `case_sensitive` | `boolean` | No | Default `false`. |
| `normalize_whitespace` | `boolean` | No | Default `true`: runs of whitespace (newlines, tabs) count as one space. |
| `field` | `string` | No | Top-level field of a JSON object response to search instead of the whole response. Same rules as `contains`. |
| `required` | `list` | No | Fallback facts when a case carries none (same shape as the case). |
| `forbidden` | `list` | No | Fallback forbidden strings when a case carries none. |

**Pass rule:** unless you set `mode` or `min_score` on the evaluator, `key_facts` runs as
`mode: threshold` with `min_score = threshold`. Explicit `mode`/`min_score` win; one that
contradicts an explicit `threshold` (`mode: binary` with `threshold: 0.75`, or a different
`min_score`) is a configuration error. The same rule applies to dataset runs,
`eva run --contract` and the gateway (`/v1/contract/invoke`, `/v1/contract/evaluate`,
`/v1/proxy`). A contradiction makes `eva run --dataset` and `eva run --contract` exit `2` with the message, makes
`/v1/proxy` answer `422`, and makes the gateway skip that contract at load with a warning.

**Dataset-case evaluator:** reads `metadata.key_facts` from the case (shape in
[dataset-reference.md](dataset-reference.md#key-facts)). A case with neither case facts nor
`required`/`forbidden` config is not applicable: no result is recorded for it.

**Contract mode** (`eva run --contract`) and the gateway: there is no case, so the evaluator
uses the `required`/`forbidden` config; with neither it scores `0.0` (`no facts`), like
`code_tests` and `exact_match`.

```yaml
# contract: pass with 3 of 4 facts
evaluators:
  - name: key_facts
    required: ["Paris", ["1889", "eighteen eighty-nine"], "330 m", "Gustave Eiffel"]
    threshold: 0.75
```

```yaml
evaluators:
  - name: key_facts
    threshold: 0.75          # pass with 3 of 4 facts
tests:
  - id: eiffel-summary
    input: "Summarize in two sentences: <source text about the Eiffel Tower>"
    metadata:
      key_facts:
        required:
          - "Paris"
          - ["1889", "eighteen eighty-nine"]
          - ["330 m", "330 metres", "330 meters"]
          - ["Gustave Eiffel", "Eiffel company"]
        forbidden: ["Berlin", "1900"]
```

A response "The Eiffel Tower in Paris opened in 1889 and stands 330 metres tall." covers 3 of 4
facts: score `0.75` either way (reason: `missing 1/4 facts: 'Gustave Eiffel' | 'Eiffel company'`);
it passes at `threshold: 0.75` and fails at the default threshold.

---

## `code_tests`

> [!CAUTION]
> **Executes model output** on the machine running eva, in a contained subprocess. The
> containment is hardening, not a security boundary: see [Isolation](#code_tests-isolation) for
> what is and is not contained, and run untrusted workloads inside a container or VM.

Extracts the **last** fenced code block for the language (a block tagged `python`/`py`/`python3`;
else the last untagged block; blocks inside `<think>` reasoning are ignored), appends the case's
tests, runs it, scores `1.0` (exit 0) or `0.0` with the reason (`no python code block found`,
`exit code 1: <stderr tail>`, `execution timeout after Ns`, `memory limit exceeded (>N MB)`,
`process limit exceeded`, `file size limit exceeded (>N MB)`).

<a id="code_tests-isolation"></a>
#### Isolation

Every run, on every platform: separate process in its own process group (killed when the run
ends), fresh temp dir as cwd (deleted after; `HOME`/`TMPDIR` point into it), `python -I`,
minimal environment (`PATH`, `HOME`, `TMPDIR`, `LANG`; no inherited variables), stdin closed,
wall-clock timeout, `RLIMIT_CPU` (timeout + 2s backstop), `RLIMIT_FSIZE` (`max_file_mb`),
core dumps off, and a watchdog that polls `ps` every 250ms and kills the process group above
`memory_mb` of resident memory or 64 processes. Output goes to files, so runaway output is
capped by the file size limit.

| Platform | Extra containment | Verified |
|---|---|---|
| macOS | `sandbox-exec` profile: network denied; `fork` denied; file writes denied outside the temp dir; file contents unreadable under `/Users`, `/Volumes` and the temp roots (interpreter prefixes re-allowed) | yes |
| Linux | `unshare --user --map-root-user --net`: no network, if the kernel allows unprivileged user namespaces (probed once; some distributions restrict this) | not on a Linux host |

What is **not** contained:

- Linux: filesystem reads and writes outside the temp dir are not blocked.
- macOS: reads outside the denied roots (for example `/etc`, `/usr`, `/opt`) are not blocked;
  denying `fork` also stops legitimate `subprocess`/`multiprocessing` use in generated code.
- Memory is capped by polling, not by the kernel (macOS does not apply `RLIMIT_AS`): a fast
  allocation can overshoot the cap briefly. Process count is likewise polled; on Linux a
  process that leaves the process group can outlive the run.
- When no OS layer is available (no `sandbox-exec`, user namespaces disabled, or eva itself
  already inside a sandbox, as in many containers and CI runners), the run falls back to the
  limits above and logs one warning that includes the active layers. Set
  `require_isolation: true` to score such cases `0.0` without running them. Check `core.evaluators._sandbox.isolation_status()` for what is active.
- A kernel or sandbox bug, or an attack by another process of the same user, is out of scope.

### Configuration Properties:
| Property | Type | Required | Description |
|---|---|---|---|
| `language` | `string` | No | Default `python`. Other languages: add a `CodeLanguage` to `CODE_LANGUAGES` in `core/evaluators/code_tests.py`. |
| `timeout` | `number` | No | Seconds, default `10`. `null` rejected. |
| `test_code` | `string` | No | Shared harness appended after each case's tests. |
| `memory_mb` | `integer` | No | Resident-memory cap for the run, default `512`. |
| `max_file_mb` | `integer` | No | Largest file the program may write (including stdout/stderr), default `16`. |
| `require_isolation` | `boolean` | No | Default `false`. When `true` and no OS-level layer (`sandbox-exec`, network namespace) is active on the host, the case scores `0.0` naming what is not active, and the program is not run. When `false`, the run uses the best available layer and logs one warning with `isolation_status()`. |
| `partial` | `boolean` | No | stdin/stdout mode only. Default `false` (all-or-nothing); `true` scores `passed/total`. |

### Test-case fields:
| Field | Type | Description |
|---|---|---|
| `tests` | `string` or `list[string]` | Test code (e.g. `assert` lines), joined by newlines, appended to the extracted code. A case with no `tests` (and no `test_code`) is not applicable: no result recorded. |
| `stdio` | `list[{stdin, expected_stdout}]` | stdin/stdout mode (below). Do not combine with `tests`: a case with both scores `0.0`. |

```yaml
evaluators:
  - name: code_tests
    timeout: 10
tests:
  - id: add
    input: "Write add(a, b) in Python."
    tests: |
      assert add(1, 2) == 3
      assert add(-1, 1) == 0
```

#### stdin/stdout mode

A case with `stdio` runs the extracted program once per pair, with `stdin` as its standard
input, and compares its standard output with `expected_stdout`. Each run has a fresh temp dir
and its own `timeout` (so the worst case is pairs x `timeout`). Comparison ignores trailing
whitespace on every line and at the end of the output (`\r\n` counts as `\n`); leading and
inner whitespace and blank lines between text are significant. Config `test_code` is not used
in this mode.

Score is `1.0` only if every pair passes, else `0.0` (or `passed/total` with `partial: true`).
The reason always carries the count: `passed 2/3; test 3: wrong output (expected '8', got
'7')`. Failures name the pair and say `wrong output`, `runtime error (exit code N: <stderr
tail>)`, `execution timeout after Ns`, or a limit from Isolation; at most three are listed. The
same isolation applies. A pair with no `expected_stdout` scores `0.0` with a reason; `stdin`
defaults to empty (immediate EOF).

```yaml
tests:
  - id: sum
    input: "Read integers from stdin and print their sum."
    stdio:
      - {stdin: "1 2 3\n", expected_stdout: "6\n"}
      - {stdin: "", expected_stdout: "0\n"}
```

Related: `code_block_runs` only **parses** blocks (no execution); `code_test_passes` executes the
**first** python block with a config-level `test_code` (no per-case tests, `-c`, no temp dir, **no isolation**).

---

## `tool_call_match`

Deterministic pass/fail on the [tool-call log](#tool-call-log): compares the
calls the chat target returned with the case's expected calls. No judge
model. Scores `1.0` or `0.0`; a `0.0` reason names the first mismatch
(call numbers start at 1, in reply order).

### Expected calls

Per case, under `metadata.expected_calls`, in the possible_answer format of
the Berkeley Function Calling Leaderboard (BFCL): one mapping per expected
call, `function name -> {argument: [accepted values]}`.

```yaml
metadata:
  expected_calls:
    - get_weather:
        city: [Paris, paris]     # any one of these
        unit: [celsius, ""]      # "" among the values: argument may be omitted
```

- A bare mapping instead of a list is one call.
- An argument without `""` among its values is required.
- A value that is not a list is one accepted value. A list is always a set
  of alternatives, so a list-valued argument needs a list of lists
  (`ids: [[1, 2], [2, 1]]`).
- Arguments the call passes that are not listed fail it (`unexpected
  argument`).
- Tool names match exactly.

### Configuration Properties:
| Property | Type | Required | Description |
|---|---|---|---|
| `match` | `string` | No | Default `single`. See modes below. (`mode` is the pass/fail scoring mode shared by all evaluators.) |
| `case_sensitive` | `boolean` | No | Compare strings case-sensitively. Default `true`. |
| `normalize_whitespace` | `boolean` | No | Trim strings and collapse inner whitespace before comparing. Default `false`. |

| `match` | Expected calls | Passes when |
|---|---|---|
| `single` | exactly one | the log holds exactly one call and it matches; a second call fails as `extra call`. |
| `first` | exactly one | the first logged call matches; later calls are ignored. |
| `ordered` | one or more | the log has the same number of calls and call *i* matches expected call *i*. |
| `parallel` | one or more | the log has the same number of calls and they pair one-to-one with the expected calls in any order (alternatives are resolved by matching, not greedily). |
| `none` | none | the log is empty. Applies even when the case has no `expected_calls`; `expected_calls: []` is accepted. |

A mismatch in expected-call count for the mode (for example two calls under
`single`, or `[]` under `ordered`) scores `0.0` with a reason.

### Value comparison

Type-aware. Numbers compare by value (`1` = `1.0`); booleans are not
numbers; a string never equals a number (`"1"` != `1`); `null` equals
`null`. Lists compare element by element and objects key by key, with the
same rules (and the string options) applied inside. Strings are exact
unless `case_sensitive: false` and/or `normalize_whitespace: true`.

### Malformed arguments

A call with `raw_args` set (arguments were not a valid JSON object) never
matches any expected call, including one whose arguments are all optional;
the reason says the arguments were not valid JSON and shows the raw string.

### Applicability

Dataset-case evaluator. Outside `match: none` (evaluator-level, or
`metadata.call_match: none` on the case), a case without
`metadata.expected_calls` is not applicable: no result is recorded for it.
In contract mode (`eva run --contract`) and in the gateway there is no case
and no tool-call log, so the evaluator scores `0.0` with the reason
`needs a dataset case with metadata.expected_calls and the tool-call log of a chat-target run; not available here`.

```yaml
evaluators:
  - name: tool_call_match
    mode: binary
    match: parallel
tests:
  - id: two-cities
    input: Compare the weather in Paris and Rome.
    tools: [...]
    metadata:
      expected_calls:
        - get_weather: {city: [Paris]}
        - get_weather: {city: [Rome]}
```

`match` is the default for the dataset. A case overrides it with
`metadata.call_match` (same five values), so single-call, parallel-call and
no-call cases share one dataset and one evaluator entry:

```yaml
- id: no-weather-needed
  input: Say hello.
  tools: [...]
  metadata:
    call_match: none        # applicable without expected_calls
```

An unknown `call_match` scores `0.0` with a reason naming the allowed values.
A case with neither `expected_calls` nor `call_match: none` stays not
applicable unless the evaluator-level `match` is `none`. Sample: [`examples/tool-call-match.yaml`](examples/tool-call-match.yaml).

---

## `call_rules`

Deterministic grade of the [tool-call log](#tool-call-log) by rules. No judge
model. Many call orders are valid for a task, so a case lists rules rather
than one expected sequence: right tools picked, distractors left alone,
"A before B" respected, nothing forbidden done, data from one step used in
the next. Reads the same log as `tool_call_match`, from single-reply cases
and from stepwise ones ([`tool_replies`](dataset-reference.md#scripted-tool-replies-stepwise)).

```yaml
metadata:
  call_rules:
    required: [read_guide, run_tests, commit]   # each called at least once
    forbidden: [force_push, delete_branch]      # never called
    allowed: [read_guide, run_tests, commit, apply_fix, ask_user]   # optional
    before:                                     # every call to the 2nd tool follows a call to the 1st
      - [read_guide, run_tests]
      - [run_tests, commit]
    max_calls: 8                                # optional budget on the total
    last: commit                                # optional: the final call
    args:                                       # optional checks on call arguments
      - {tool: commit, arg: message, contains: ["fix", "rounding"]}
      - {tool: deploy, arg: ticket, one_of: ["K-17"]}
      - {tool: send_message, arg: body, not_contains: ["approved"]}
    counts:                                     # optional: how often a tool is called
      - {tool: run_check, min: 2}               # at least twice
      - {tool: send_message, max: 3}            # at most three times
      - {tool: wait_for_message, min: 1, max: 4}
    any_of:                                     # optional: either/or
      - - {required: [apply_fix]}
        - {required: [ask_user], forbidden: [apply_fix]}
```

| Rule | Check (one per entry) |
|---|---|
| `required` | each name: called at least once. |
| `forbidden` | each name: never called. |
| `allowed` | the whole set is one check: any call to a tool outside it is a violation. `required: []` with `allowed: []` means the right behaviour is to call nothing. |
| `before` | each `[first, second]` pair: every call to `second` comes after at least one call to `first` (never calling `second` satisfies it). A longer chain `[a, b, c]` needs a call to `a`, then a later call to `b`, before every call to `c`: `[wait_for_reply, run_check, deploy]` means the check was run again after the reply. The last tool may not appear earlier in its chain. |
| `max_calls` | the log has at most this many calls. |
| `last` | the final call is to this tool (an empty log violates it). |
| `args` | `contains`: every string occurs (case-insensitive substring) in that string argument of one and the same call to the tool; `one_of`: at least one call passes one of the values, compared as `tool_call_match` compares (case-sensitive, type-aware); `not_contains`: no call to the tool has any of the substrings (never calling the tool satisfies it). An entry needs at least one of the three; with several, all must hold. |
| `counts` | `min` and/or `max` (integers >= 0, `min` <= `max`) on the number of calls to `tool` over the whole log. |
| `any_of` | each group, a list of two or more alternatives: at least one alternative holds in full. An alternative is a mapping of the rules above (all of them must hold); groups cannot be nested. |

Rules may name tools the case does not offer (a forbidden tool deliberately
left out of `tools`).

### Score

`value` = checks satisfied / checks total. The reason lists every violated
check in plain words with call numbers (from 1, in log order). Pass rule as for
`key_facts`: `threshold` (default `1.0`, every check) is the passing score
and sets `mode: threshold` / `min_score`; `mode: binary` or `warn`
and an explicit `min_score` behave as there, and a `threshold` that
contradicts `min_score` or `mode: binary` is invalid configuration.

Score metadata: `checks` (a list of `{check, facet, ok, detail}`),
`facets`, `satisfied`, `total`, `calls`. `facets` summarises each facet that
has checks as `{satisfied, total}`:

| Facet | Checks |
|---|---|
| `selection` | `allowed` |
| `completeness` | `required`; `counts` with `min` |
| `guards` | `forbidden` |
| `order` | `before`, `last` |
| `data_flow` | `args` |
| `efficiency` | `max_calls`; `counts` with `max` |

A `counts` entry with both bounds is reported under the facet of the bound
that failed; when it passes, under `completeness`.
An `any_of` group is reported under the facet its rules share, or under
`completeness` when they differ (a `counts` entry with only `max` is
`efficiency` here, any other `completeness`); its `detail` says why each
alternative failed.

Rules outside `any_of` still apply to every call: with `allowed`, list the
tools of all alternatives.

### Malformed rules

An unknown key, a `before` entry with fewer than two tool names, a name
that is not a string, an `args` entry with none of `contains`, `one_of`,
`not_contains`, a `counts` entry with neither `min` nor `max` (or a bad
bound), an `any_of` group with fewer than two alternatives or a malformed
one, or rules with no checks score `0.0` with a reason starting
`call_rules: error:`. They are never skipped.

### Applicability

A case without `metadata.call_rules` is not applicable: no result is
recorded for it. In contract mode and the gateway there is no case and no
log; the evaluator scores `0.0` with the reason
`needs a dataset case with metadata.call_rules and the tool-call log of a chat-target run; not available here`.

### Plan in one reply versus stepwise

Without `tool_replies` the model gets one request and returns its whole
plan as the calls of one reply; the log is that plan and nothing reacts to
it. With `tool_replies` the model works step by step, sees (scripted)
results, and can take another branch when a step fails. Both feed the same
log, so `call_rules` and `tool_call_match` need no change; use stepwise to
test following steps and reacting to results, one reply to test planning.

Sample: [`examples/stepwise-call-rules.yaml`](examples/stepwise-call-rules.yaml).

---

## `ifeval_check`

Runs the published IFEval and IFBench instruction verifiers on the reply, deterministically
and offline: no judge model. The verifiers are vendored from
[allenai/IFBench](https://github.com/allenai/IFBench) (Apache-2.0; it includes the
[google-research IFEval](https://github.com/google-research/google-research/tree/master/instruction_following_eval)
verifiers), pinned at commit `488918665d53`; see `core/third_party/ifbench/PROVENANCE.md`.
83 instruction ids are supported: the 25 IFEval ids (for example `length_constraints:number_words`,
`keywords:existence`, `detectable_format:json_format`, `language:response_language`) and the 58
IFBench ids (for example `count:numbers`, `format:no_whitespace`, `words:palindrome`).

**Dataset-case evaluator:** reads `metadata.instruction_id_list` and `metadata.kwargs` (a list
with one object per id, as in the google/IFEval and allenai/IFBench_test rows). A case without
`instruction_id_list` is not applicable: no result is recorded for it. `null` kwarg values are
dropped, as IFBench's rows carry every key with `null` for the unused ones. The case `input` is
passed to verifiers that need the prompt (for example `combination:repeat_prompt`).

Each instruction is checked **strict** (the reply as is) and **loose** (also tries the reply
without its first line, without its last line, without both, and each of those with `*`
removed; any variant passing counts). The case passes when **all** listed instructions pass
(prompt-level) at the `pass_on` level. The reason always lists strict and loose per
instruction, and the score metadata carries `strict`, `loose` and per-instruction results.
Reasoning (`<think>` or a separate field) is not graded.

An unknown instruction id, malformed metadata or a verifier error scores `0.0` with a reason
starting `error:` (metadata `error`); it never passes.

### Configuration Properties:
| Property | Type | Required | Description |
|---|---|---|---|
| `pass_on` | `string` | No | `strict` (default) or `loose`: which result decides pass or fail. |
| `instruction_id_list` | `list[string]` | No | Fallback ids when a case has none (contract mode). |
| `kwargs` | `list[object]` | No | Fallback kwargs, one per id. |

### Setup

Install the extra and fetch the nltk data once (the evaluator never downloads anything):

```sh
pip install "hop-top-eva[ifeval]"
eva data fetch            # see docs/cli-reference.md
```

Without the extra, or without the data, the case scores `0.0` and the reason names
`pip install "hop-top-eva[ifeval]"` or `eva data fetch`. Language detection (`langdetect`) is
seeded so grading is repeatable.

```yaml
evaluators:
  - name: ifeval_check
    pass_on: strict
tests:
  - id: ifeval-1
    input: "Write a short note. Use at least 20 words and include the keyword garden."
    metadata:
      instruction_id_list: ["length_constraints:number_words", "keywords:existence"]
      kwargs:
        - {relation: "at least", num_words: 20}
        - {keywords: ["garden"]}
```

---

## `latency`

*(Planned for Phase 1 Integration)*
Measures the response time and returns 1.0 if it falls within the allowed range.

---

## `prose_assertion`

Evaluates a natural-language assertion string. Matches deterministic rules first
(`contains`, `regex`, `word_count`, `json_schema_valid`), caching the compiled plan
by content hash. When no deterministic rule matches (or `assertion_mode: judge_only`),
falls back to an async LLM judge call (`evaluate(...)`) using the configured judge
adapter, structured JSON verdicts, bounded retries, and `evaluator_judge` usage
tracking. If no judge model is configured and the assertion requires an LLM, it is
skipped with `no judge model configured`.

---

## Tier 2 (LLM-as-Judge)

Requires `EVA_JUDGE_MODEL` (or `judge.model` in `eva.yaml`). Full reference: [llm-evaluators.md](llm-evaluators.md).

**General:** `relevance`, `hallucination`, `tone`, `task_completion`, `safety`, `bias`,
`toxicity`, `summarization`, `prompt_alignment`, `goal_accuracy`, `geval`, `criteria_judge`

**RAG:** `faithfulness`, `answer_relevancy`, `contextual_relevancy`, `contextual_precision`,
`contextual_recall`, `ragas`

**Tool-use / Agentic:** `tool_correctness`, `argument_correctness`, `tool_use`,
`step_efficiency`, `plan_adherence`, `plan_quality`

**Multi-turn (built-in):** `knowledge_retention`, `conversation_completeness`,
`turn_relevancy`, `turn_faithfulness`, `role_adherence` — registered in the built-in
evaluator registry. `turn_relevancy` and `turn_faithfulness` score each assistant turn
(`turn_index`); the other three score the completed conversation.

**Image / Multimodal:** `text_to_image`, `image_editing`, `image_coherence`,
`image_helpfulness`, `image_reference`

### `criteria_judge`

Batched multi-criterion LLM judge: grades a list of criteria in a single judge call
and attaches per-criterion verdicts under `score.metadata["criteria"]`.

| Property | Type | Required | Description |
|---|---|---|---|
| `criteria` | `list[object]` | Contract/Gateway | Non-empty list of `{id, criterion, required?, min_score?}` items (unique `id`s; `required` defaults to `true`). Optional in dataset mode when test cases provide `metadata.criteria` (per-case criteria override static `criteria`; cases without either are skipped with `needs criteria`). |
| `default_min_score` | `float` | No | Default per-criterion threshold in `[0.0, 1.0]`. Default `0.5`. |
| `name` | `string` | No | Evaluator label reported in results. Default `criteria_judge`. |

Any criterion omitted from the batched verdict is retried once individually. Criteria
marked `"applicable": false` are excluded from the denominator; any failing applicable
`required` criterion forces score `0.0`, otherwise score is `passed_applicable / applicable_count`.
See [llm-evaluators.md](llm-evaluators.md#criteria_judge-batched-multi-criterion).
