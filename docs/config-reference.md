# eva.yaml Config Reference

Complete reference for `eva.yaml` dataset/contract configuration files.

---

## Dataset YAML

Controls which tests run, against which agent, with which evaluators.

### Full example

```yaml
name: refund_suite
target: http://localhost:8000/chat
evaluators:
  - name: contains
    mode: binary
  - name: no_pii
    mode: warn
tests:
  - id: test_01
    input: "Refund order 123"
  - id: test_02
    input: "What is my balance?"
    expected_output: "balance"
    metadata:
      category: account
```

### Root fields

| Field        | Type     | Required | Default | Description                          |
|--------------|----------|----------|---------|--------------------------------------|
| `name`       | `string` | Yes      | —       | Suite name; used in result storage.  |
| `target`     | `string` | Yes      | —       | Agent endpoint URL.                  |
| `evaluators` | `list`   | No       | `[]`    | Evaluator refs applied to each test. |
| `tests`      | `list`   | No       | `[]`    | List of `EvaTestCase` objects.       |

### `tests[*]` fields

| Field             | Type     | Required | Default | Description                      |
|-------------------|----------|----------|---------|----------------------------------|
| `id`              | `string` | Yes      | —       | Unique test identifier.          |
| `input`           | `string` | Yes      | —       | Prompt/request sent to agent.    |
| `expected_output` | `string` | No       | `null`  | Used by `contains` evaluator.    |
| `metadata`        | `object` | No       | `{}`    | Arbitrary key-value annotations. |

### `evaluators[*]` fields (dataset-level)

| Field       | Type     | Required | Default    | Description                             |
|-------------|----------|----------|------------|-----------------------------------------|
| `name`      | `string` | Yes      | —          | Evaluator ID (`contains`, `regex`, …).  |
| `mode`      | `string` | No       | `"binary"` | `binary` \| `threshold` \| `warn`.     |
| `min_score` | `float`  | No       | `1.0`      | Minimum score for `threshold` mode.     |

---

## Contract YAML

Defines behavioral guarantees for an agent; used by `eva contract validate/diff`.

### Full example

```yaml
name: refund_policy
provider: billing-agent
consumer: support-agent
request_schema:
  type: object
  required: [order_id]
  properties:
    order_id: { type: string }
evaluators:
  - name: json_schema_valid
    mode: binary
  - name: no_discount_violation
    mode: binary
retry_policy:
  max_retries: 3
  hint: "Ensure response is valid JSON; discount <= 20%"
  backoff_ms: 500
```

### Root fields

| Field            | Type     | Required | Default | Description                               |
|------------------|----------|----------|---------|-------------------------------------------|
| `name`           | `string` | Yes      | —       | Contract identifier.                      |
| `provider`       | `string` | Yes      | —       | Agent providing the service.              |
| `consumer`       | `string` | No       | `null`  | Agent consuming the service.              |
| `request_schema` | `object` | No       | `{}`    | JSON Schema for incoming request.         |
| `evaluators`     | `list`   | No       | `[]`    | Evaluator refs (same shape as dataset).   |
| `retry_policy`   | `object` | No       | —       | Retry config (see below).                 |

### `retry_policy` fields

| Field         | Type     | Default | Description                             |
|---------------|----------|---------|-----------------------------------------|
| `max_retries` | `int`    | `2`     | Max retry attempts on failure.          |
| `hint`        | `string` | `null`  | Injected into retry prompt as guidance. |
| `backoff_ms`  | `int`    | `0`     | Delay between retries (milliseconds).   |

---

## Judge (`eva.yaml`)

Model for Tier 2 (LLM-judge) evaluators, read by `eva run --dataset`.

```yaml
judge:
  model: openai/my-judge-model        # LiteLLM model id; unset = judge evaluators skipped
  base_url: http://localhost:11434/v1 # OpenAI-compatible endpoint (self-hosted, proxy)
  api_key_env: MY_JUDGE_KEY           # NAME of the env var holding the key
  timeout_s: 60                       # per-request timeout, seconds
  params: {}                          # extra LiteLLM kwargs (e.g. temperature)
```

| Key | Env override | Description |
|-----|--------------|-------------|
| `model` | `EVA_JUDGE_MODEL` | LiteLLM model id. None configured: judge evaluators are skipped with a reason, run not failed. |
| `base_url` | `EVA_JUDGE_BASE_URL` | OpenAI-compatible endpoint. Without `api_key_env`, a placeholder key is sent (ambient `OPENAI_API_KEY` is not forwarded). |
| `api_key_env` | | Env var NAME holding the key; never put the key in the file. Unset variable: exit `2`. |
| `timeout_s` | | Per-request timeout, seconds. |
| `params` | | Extra kwargs passed to LiteLLM. |

See [llm-evaluators.md](llm-evaluators.md).

---

## Observability (`eva.yaml`)

How `eva run` and `eva serve` store artifacts. Read from the `eva.yaml`
found in the current or a parent directory. An invalid value (a pattern that
is not a valid regex, a negative number) is an error when the command starts:
`eva run`, `eva serve` and `eva store prune` print it and exit `2` before any
request is made or any row is written.

```yaml
observability:
  sample_rate: 1.0               # 0.0-1.0; fraction of gateway requests with artifact writes
  redaction_patterns:            # regexes; matches replaced with [REDACTED]
    - 'sk-[A-Za-z0-9]{8,}'
  artifact_max_size_bytes: 0     # stored content above this is truncated; 0 = unlimited
  retention_ttl_days: 0          # default age for `eva store prune`; 0 = none configured
```

| Key | Default | Description |
|-----|---------|-------------|
| `sample_rate` | `1.0` | Gateway only. See [observability-data-model.md](observability-data-model.md#gateway-traffic). |
| `redaction_patterns` | `[]` | Python regexes (`re`, `DOTALL`). Every match in an artifact's content is replaced with `[REDACTED]` before the artifact is written, for every artifact kind (`request`, `response`, `reasoning`, `tool_args`, `tool_result`) on both write paths: `eva run` and the `eva serve` gateway. The raw text of a tool call's arguments kept when they were not valid JSON is redacted too. The raw content is never stored. Evaluator reasons and error text are not artifacts and are not redacted. |
| `artifact_max_size_bytes` | `0` | Maximum stored size, in UTF-8 bytes, of an artifact's `text_content` or `json_content`. Longer content is cut to the cap (never mid-character) when it is written. Redaction runs first, so a secret that straddles the cut is already replaced. A truncated artifact is recognisable by `size_bytes` larger than its stored content; see [observability-data-model.md](observability-data-model.md#redaction-size-cap-and-retention). `0` = no cap. |
| `retention_ttl_days` | `0` | Default for `eva store prune --older-than-days`. Nothing is deleted at start-up or during a run; only that command deletes. `0` = none configured: `eva store prune` then requires the flag. |

Precedence: the `eva.yaml` found by walking up from the current directory
(none found: all defaults). There are no environment overrides for these keys.
`--older-than-days` overrides `retention_ttl_days` for one prune.

---

## JSONL Dataset

Alternative to YAML for data-science workflows.

```
{"id": "t1", "input": "Refund order 123"}
{"id": "t2", "input": "Check balance", "expected_output": "balance"}
```

- One JSON object per line.
- Same fields as `tests[*]` in YAML format.
- `--target` flag **required** when using JSONL (no root `target` field).
- No `evaluators` inline — configure via `eva run` flags or plugins.

---

## Environment variables

| Variable           | Default                     | Description                     |
|--------------------|-----------------------------|---------------------------------|
| `EVA_JUDGE_MODEL`  | _(none)_                    | LLM used for Tier 2 evaluators; overrides `judge.model`. |
| `EVA_JUDGE_BASE_URL` | _(none)_                  | OpenAI-compatible judge endpoint; overrides `judge.base_url`. |
| `OPENAI_API_KEY`   | _(none)_                    | Key for hosted OpenAI judge models (LiteLLM default). Not used with `judge.base_url`. |

Place in `.env` at project root; Eva loads it automatically via `python-dotenv`.

---

## Run storage schema

The SQLite run store (`EVA_STORAGE`, default `.eva/state.db`) has a stored
schema version, separate from the Eva release version:

| Schema version | Change |
|----------------|--------|
| `1.0.0` | Run rows without `skipped` |
| `1.1.0` | Adds `runrecord.skipped_json` (nullable JSON list); older rows read back as `[]` |

On every open Eva creates missing tables, then checks the version. A
database from before `1.1.0` is backed up, then migrated once; later opens do
nothing. A new database is created at the current version without a
migration. In-memory databases (`sqlite://`) are not versioned.

Files for `<db file>` (for example `.eva/state.db`) sit beside it in
`<db file>.schema/`:

| Path | Content |
|------|---------|
| `state/version` | Recorded schema version |
| `state/.lock` | Lock file held while the migration runs |
| `backups/state/pre-<version>/<db file name>` | Copy of the database taken before a migration |

The column is added in one transaction. If the migration or its check fails,
the database keeps or returns to its previous shape (restored from the
backup when needed), `SqliteStorage` raises `StorageMigrationError` naming
the database and the step, and nothing continues on a half-migrated store; the
next open retries. Keep `<db file>.schema/` with
the database when moving or copying it. For PostgreSQL storage see
[eva-postgres](plugins-guide.md#eva-postgres).
