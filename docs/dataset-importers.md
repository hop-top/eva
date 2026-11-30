# Dataset Importers

`eva dataset import` samples cases from public benchmark sets and appends them
to an [append-only dataset](dataset-reference.md#append-only-datasets). The
sample is seeded and repeatable, a larger sample only appends, and every case
carries provenance, so results already stored for earlier cases stay valid.

```bash
mkdir pool && printf 'name: pool\ntarget: {provider: openai, base_url: http://localhost:8080/v1, model: m}\nappend_only: true\nevaluators:\n  - {name: final_answer}\n  - {name: code_tests, timeout: 30}\n' > pool/dataset.yaml
eva dataset import mmlupro --into pool --n 20 --seed 7 --dry-run
eva dataset import mmlupro --into pool --n 20 --seed 7     # appends 20
eva dataset import mmlupro --into pool --n 50 --seed 7     # appends exactly 30 more
eva dataset import mmlupro --into pool --n 50 --seed 7     # no-op
```

## Sources

| Source | Upstream | Licence stamped on cases | Category | Evaluator |
|---|---|---|---|---|
| `babilong` | `RMT-team/babilong`, configs `8k` and `16k`, splits `qa1`-`qa5` | Apache-2.0; BSD (bAbI) | `long-context` | `final_answer` |
| `mmlupro` | `TIGER-Lab/MMLU-Pro`, `test` | MIT | `reasoning` | `final_answer` |
| `summedits` | `Salesforce/summedits`, `train` | CC-BY-4.0 | `summarizing` | `final_answer` |
| `humanevalplus` | `evalplus/humanevalplus`, `test` | Apache-2.0 | `coding` | `code_tests` (`timeout: 30`) |
| `mbppplus` | `evalplus/mbppplus`, `test` | Apache-2.0 | `coding` | `code_tests` (`timeout: 30`) |
| `naturalplan` | `google-deepmind/natural-plan`, `data/calendar_scheduling.json` | CC-BY-4.0 | `executive-assistant` | `final_answer` |
| `bfcl` | `ShishirPatil/gorilla`, `berkeley-function-call-leaderboard/bfcl_eval/data` (BFCL V4, single turn) | Apache-2.0 | `tool-calling` | `tool_call_match` |
| `ifeval` | `google/IFEval`, `train` | Apache-2.0 | `instruction-following` | `ifeval_check` |
| `ifbench` | `allenai/IFBench_test`, `train` | none: **refused** | - | - |
| `zebralogic` | `WildEval/ZebraLogic`, `mc_mode` | none: **refused** | - | - |

Where each licence was read (2026-11-27):

- MMLU-Pro, SummEdits, HumanEval+, MBPP+: the `license` field of the Hugging
  Face dataset card (`mit`, `cc-by-4.0`, `apache-2.0`, `apache-2.0`). The
  importer re-reads it on every run and refuses to import when it no longer
  matches.
- BABILong: the card has no `license` field; its "License" section states the
  code is Apache-2.0 and that the data comes from PG-19 (Apache-2.0) and bAbI
  (BSD).
- Natural Plan: the repository README states software is Apache-2.0 and all
  other materials, which include the data, CC-BY.
- BFCL: the `ShishirPatil/gorilla` repository's `LICENSE` file is Apache-2.0
  (the data is read from the repository, not the Hugging Face copy, which is V3).
- IFEval: the `license` field of the Hugging Face dataset card (`apache-2.0`),
  re-read on every run.
- IFBench_test: the dataset card has no `license` field, only a "License"
  paragraph in its README body naming ODC-BY-1.0 with a note on third-party
  model output. The importer refuses it (exit `2`) until a licence is confirmed
  upstream; the sampling, admission and case layout are in place, so enabling it
  is a one-line registry change.
- ZebraLogic: the dataset card states no licence and the repository has no
  licence file, so it cannot be imported. `eva dataset import zebralogic`
  exits `2`. It becomes importable once an upstream licence is confirmed.

Sets under non-commercial licences are not offered: a case's licence is
recorded so that such a set never lands in a dataset that is redistributed.

### What each case looks like

| Source | `input` | `expected_output` / `tests` | Extra `metadata` |
|---|---|---|---|
| `babilong` | the long text, the question, "answer with a single word" and a `Final answer: <word>` instruction | `expected_output`: the target word | `context` (`8k`/`16k`), `task` (`qa1`-`qa5`) |
| `mmlupro` | question, lettered options (A-J), `Final answer: <letter>` instruction | `expected_output`: the answer letter | `subject`: upstream category |
| `summedits` | document, summary, `Final answer: consistent` / `inconsistent` instruction | `expected_output`: `consistent` or `inconsistent` | `domain` |
| `humanevalplus` | the function prompt, "reply with one python block" | `tests`: the EvalPlus test plus `check(entry_point)` | - |
| `mbppplus` | the task text, required function name and the first assertion, same reply instruction | `tests`: the EvalPlus test | - |
| `naturalplan` | the 0-shot prompt plus a `Final answer: <Day>, <HH:MM> - <HH:MM>` instruction | `expected_output`: the slot of the golden plan | `people`, `days` |
| `bfcl` | the user message, verbatim; `tools`: the offered functions in OpenAI format | `metadata.expected_calls` (accepted values per argument; none for the no-call groups) | `group`, `call_match` (`single`, `parallel` or `none`) |
| `ifeval`, `ifbench` | the prompt, verbatim | `metadata.instruction_id_list`, `metadata.kwargs` | - |

Always set: `category` (a per-category score key), `source`, `licence`,
`added` (the import date) and `origin: import`.

`source` reads `<upstream>:<config>/<split>#<row>@<revision>` for Hugging Face
sets (`<revision>` is the first 12 characters of the dataset repository's head
commit when the rows were read) and `google-deepmind/natural-plan:calendar_scheduling#<key>@<commit>`
for Natural Plan. `metadata` is not part of the case hash, so a changed
revision never makes a re-import conflict.

### Case ids

Ids come from the upstream row identity, never from the position in the
sample: `babilong-<config>-<split>-<row>` (e.g. `babilong-8k-qa1-013`),
`mmlupro-<question_id>`, `summedits-<id>`, `humanevalplus-<NNN>` (task number),
`mbppplus-<NNNN>` (task id), `naturalplan-<example key>`. A row keeps its id
and its case hash whatever seed or size selected it.

### Admission rules

- `babilong`: the ten cells (`8k`, `16k` x `qa1`-`qa5`) are visited in turn.
  Contexts longer than 16k are not offered.
- `summedits`: consistent and inconsistent cases alternate; documents longer
  than 12,000 characters are skipped.
- `humanevalplus`, `mbppplus`: a case is admitted only when the dataset's own
  reference solution passes the case's `tests` under the `code_tests`
  evaluator, run the way a model answer is run. Rows whose test code is
  longer than 60,000 (HumanEval+) or 30,000 (MBPP+) characters are skipped,
  and a viewer-truncated row is skipped. The EvalPlus tests import numpy only
  to compare floats; eva's `code_tests` environment has no numpy, so the
  `import numpy as np` line is replaced by a small stand-in with the same
  `allclose` semantics used there. Some references need several seconds:
  set `timeout: 30` on `code_tests`.
- `naturalplan`: cases are spread evenly over the number of attendees
  (2 to 7); an entry whose golden plan has no time slot is skipped.
- `bfcl`, `ifeval`: see the sections below.

### Tool calling: `bfcl`

Six BFCL V4 groups, visited in turn so `--n 60` gives 10 of each:
`simple_python`, `multiple`, `parallel_multiple`, `live_multiple` (expected
calls from `possible_answer/BFCL_v4_<group>.json`) and `irrelevance`,
`live_irrelevance` (no call is the right behaviour). Each case sets
`metadata.call_match` (`single` for one expected call, `parallel` for several,
`none` for the two irrelevance groups), which overrides the evaluator's
`match` per case, so one dataset and one evaluator entry grade all three:

```yaml
evaluators:
  - {name: tool_call_match}
```

The `possible_answer` files are already in the `metadata.expected_calls`
format of [`tool_call_match`](evaluators-reference.md#tool_call_match): per
call, argument to accepted values, with `""` among them for an optional
argument. Target a chat endpoint that accepts `tools`; the cases carry them.

- **Schemas.** Upstream schemas are not valid JSON Schema (`dict`, `float`,
  `tuple`, `any`, language types). Types are converted with BFCL's own
  `GORILLA_TO_OPENAPI` map (`bfcl_eval/constants/type_mappings.py`) the way its
  `convert_to_tool` does for OpenAI-compatible models: `dict` becomes `object`,
  `tuple` `array`, `any` and unknown or missing types `string`, and a `float`
  becomes `number` with `format: float` and a note appended to its description.
- **Names.** `.` in a function name becomes `_` (tool names must match
  `^[a-zA-Z0-9_-]{1,64}$`), in `tools` and `expected_calls` alike. A row whose
  names collide or stay invalid after that is skipped.
- **Skipped rows.** Anything but one turn holding one user message: eva cases
  carry a single `input` string, so rows with a system message, several
  messages or several turns are left out (87 of the 2,977 upstream rows, all in
  `live_multiple` and `live_irrelevance`); so are 4 rows offering no function.
- **Verification.** A case is admitted only when its own ground truth passes
  `tool_call_match`: a call built from the first accepted value of each
  argument (optional ones omitted) must score `1.0` under the case's
  `call_match`, an empty log must pass a `none` case, and every expected
  function and argument must exist in the converted `tools`. This also drops
  the 20 rows (about 1% of those with expected calls) whose ground truth is an object or a list of objects:
  BFCL lists alternatives per key inside those, and `tool_call_match` compares
  an object argument literally, so no answer could pass.
- **String comparison differs from BFCL's checker.** BFCL lower-cases strings
  and strips some punctuation before comparing; `tool_call_match` compares
  exactly. To get closer, set `case_sensitive: false` and
  `normalize_whitespace: true` on the evaluator. Scores are therefore not
  comparable with the published leaderboard numbers.
- Ids: `bfcl-<upstream id>` with `_` and other separators as `-`, for example
  `bfcl-simple-python-0`, `bfcl-live-multiple-0-0-0`. `metadata.source` reads
  `ShishirPatil/gorilla:<group>#<upstream id>@<commit>`.

### Instruction following: `ifeval`, `ifbench`

Rows are `google/IFEval` (541) and `allenai/IFBench_test` (300). A case keeps
the prompt as `input` and the row's `instruction_id_list` and `kwargs` in
`metadata`; the upstream rows carry every possible `kwargs` key with `null`
for the unused ones, the case keeps the keys that are set, and a number the
Hub stored as `3.0` is `3`. Ids: `ifeval-<key>`, `ifbench-<key>`.

```yaml
evaluators:
  - {name: ifeval_check, pass_on: strict}
```

A case is admitted only when every instruction id is in the vendored
registry and its verifier accepts the kwargs, built the way
[`ifeval_check`](evaluators-reference.md#ifeval_check) builds it. That check
and the grading both need the `ifeval` extra
(`pip install "hop-top-eva[ifeval]"`); without it the import stops with that
hint. Importing needs no nltk data; running `ifeval_check` does
(`eva data fetch`, once).

The coding importers **execute the upstream reference solutions** on this
machine to verify them. `code_tests` isolation is hygiene, not a sandbox: see
[the security note](evaluators-reference.md#code_tests).

## Sampling

Each source defines one deterministic order over its upstream rows. Rows are
ranked by `sha256("<source>:<cell>:<seed>:<row>")`; stratified sources
(`babilong` cells, `summedits` labels, `naturalplan` attendee counts) take
turns between strata, each with its own ranking. `--n N` takes the first `N`
admitted cases of that order. The order depends on the seed and the rows only,
so:

- same seed and source: same cases in the same order;
- `--n 20` then `--n 50` on one dataset appends exactly 30 cases and leaves
  the first 20 lines and ledger entries byte-identical;
- a different seed gives a different order over the same case ids.

Cases are written through the same path as `eva dataset add`: an id already
present with the same content hash is skipped, so a second identical import
changes nothing. A case whose id is present with different content (an
upstream edit) is refused, exit `3`, and nothing is written. Cases are
appended to `<source>.jsonl` in the dataset directory (`--file` to change)
and recorded in `dataset.lock.json`.

## `eva dataset import`

```text
eva dataset import SOURCE --into DIR [--n N] [--seed S] [--file NAME.jsonl]
                   [--dry-run] [--format text|json]
```

| Option | Meaning |
|---|---|
| `SOURCE` | `babilong`, `mmlupro`, `summedits`, `humanevalplus`, `mbppplus`, `naturalplan`, `bfcl`, `ifeval` (`ifbench` and `zebralogic` are refused) |
| `--into DIR` | Existing directory dataset with `append_only: true` (manifest `dataset.yaml`) |
| `--n N` | Cases wanted (default 20). Fewer are written when the source has fewer admissible rows |
| `--seed S` | Sampling seed, any text (default `0`) |
| `--file NAME.jsonl` | Target file inside `DIR` (default `<SOURCE>.jsonl`) |
| `--dry-run` | Fetch and report what would be added; write nothing |
| `--format` | `text` (default) or `json` |

JSON: `ok, dry_run, source, seed, requested, sampled, revision, added,
skipped, problems` (each problem `{code, id, message}` as for
`eva dataset add`).

### Exit codes

- `0`: imported, or nothing new to add.
- `1`: upstream unreachable, rate limited past the retries, or an unusable
  response. Nothing is written.
- `2`: usage or bad input: unknown source, `--format` invalid, `--n` below 1,
  directory missing or not append-only, source refused (no verified licence,
  or the card's licence changed).
- `3`: a case conflicts with or fails the dataset's integrity rules
  (same id with different content, invalid case). Nothing is written.

### Fetching

Standard library only. Rows come one at a time from the Hugging Face dataset
viewer rows API, the repository head from the Hub API (Natural Plan and BFCL:
the git smart-HTTP ref advertisement, then the raw files at that commit; BFCL
reads ten files per run). Requests are
spaced by at least 0.5 s, identify themselves as `eva-dataset-importer`, and
429/5xx/connection errors are retried with backoff (up to five tries; a
`Retry-After` header is honoured). Cases are written only after every fetch
and check has succeeded.

## Choosing evaluators

```yaml
evaluators:
  - {name: final_answer}          # answer cases: reads the last "Final answer:" line
  - {name: code_tests, timeout: 30}   # coding cases: runs the model's code block + tests
  - {name: tool_call_match}           # bfcl cases: compares logged tool calls (needs a chat target)
  - {name: ifeval_check}              # ifeval cases: instruction verifiers (needs the ifeval extra)
```

An evaluator that needs a case field is skipped for cases without it, so one
dataset can hold every source. `final_answer` compares the last
`Final answer: ...` line of the reply with `expected_output` after
normalisation (case, surrounding punctuation and markup, numbers); the
imported prompts end with the instruction for that line.
