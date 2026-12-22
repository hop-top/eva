# Changelog

All notable changes to Eva are documented here.
Format: [Keep a Changelog](https://keepachangelog.com/en/1.0.0/)
Versioning: [PEP 440](https://peps.python.org/pep-0440/)

## [0.1.0-alpha.2](https://github.com/hop-top/eva/compare/eva/v0.1.0-alpha.1...eva/v0.1.0-alpha.2) (2026-12-22)


### ⚠ BREAKING CHANGES

* **evaluators:** refusal/sentence_paragraph_count own setting renamed mode -> refusal_mode/count_mode
* **cli:** eva serve now requires a configured key store (EVA_REDIS_URL) or the --no-auth flag.

### Features

* **action:** add reusable GitHub Action for CI/CD contract evaluation ([1d63240](https://github.com/hop-top/eva/commit/1d63240c30a1366ab489548d939c22040d859af4))
* **chat:** per-case tools; record returned tool calls ([c606c82](https://github.com/hop-top/eva/commit/c606c82fb0b0273fa7c0e2b828c5f0b7ec0f3e10))
* **chat:** stepwise tool loop with scripted tool replies ([f4c4ff4](https://github.com/hop-top/eva/commit/f4c4ff4ac976d4775f38ff6973aa3637b4aa2559))
* **chat:** tool hook around stepwise calls; before chains in call_rules ([0e673fd](https://github.com/hop-top/eva/commit/0e673fdd3cecfbae972d0c9bd368836ad887ccfa))
* **cli:** --format json on runs list and runs show ([08834bb](https://github.com/hop-top/eva/commit/08834bb5fb1e6b7c95d33905c8286ffe06e41f7f))
* **cli:** add skill show/install, bundle eva-cli agent skill ([39d99fc](https://github.com/hop-top/eva/commit/39d99fc0e4e1a03403f4c4189f0252a02d4e719e))
* **cli:** eva contract validate ([831edb6](https://github.com/hop-top/eva/commit/831edb6b453759b903ddbf11e2503c885fcf71a5))
* **cli:** eva init — scaffold project structure ([097e587](https://github.com/hop-top/eva/commit/097e587242f1e3201929038acacd0bf0b0563085))
* **cli:** eva run — end-to-end evaluation flow ([ec811c5](https://github.com/hop-top/eva/commit/ec811c58701568f9a51ce046d2274b5690cb5d37))
* **cli:** eva serve command — starts FastAPI gateway with contract registry ([6fec0a9](https://github.com/hop-top/eva/commit/6fec0a901043851848fd702b86f847844e8e6fbb))
* **cli:** eva serve refuses to start unauthenticated without --no-auth ([bf41a85](https://github.com/hop-top/eva/commit/bf41a85517f691d0f9d9f14b874114e3c6cb9e0d))
* **cli:** judge evaluators in contract mode via --prompt ([fefea88](https://github.com/hop-top/eva/commit/fefea88fbdf40d7254b5f72e6d27c91c7c488556))
* **cli:** T-0031/T-0032 — rich TUI progress + JSONL e2e + --no-tui + --target validation ([8e9df16](https://github.com/hop-top/eva/commit/8e9df164d2f1cf978a9983e897160d472e70806b))
* **cli:** T-0033 — eva contract diff command ([11f851b](https://github.com/hop-top/eva/commit/11f851bcb2910fbb007c4d6da68b6a02bf7a71fc))
* **core,cli:** T-0056 — drift detection engine + eva drift report command ([12fc2d2](https://github.com/hop-top/eva/commit/12fc2d2ffc9cb3917e34f3996b495b66c12055ff))
* **core:** add batched multi-criterion criteria_judge evaluator ([dca72ef](https://github.com/hop-top/eva/commit/dca72ef80f5e7c0847845e6285926910501e9e1e))
* **core:** add goal-driven user simulator for multi-turn evaluation ([5a5fbb7](https://github.com/hop-top/eva/commit/5a5fbb755f0992c6964fb35b3e56eeb58547791f))
* **core:** add multi-turn message history to chat and URL targets ([66182b1](https://github.com/hop-top/eva/commit/66182b1f21a54aa63cab2bda19a059af23a84e34))
* **core:** add plugin parent to sys.path and --plugin CLI flag ([9bcad4a](https://github.com/hop-top/eva/commit/9bcad4a0ef204604e68e355bc828954ac96d67bb))
* **core:** add repeated dataset runs with pass@k and pass^k aggregation ([331a9a8](https://github.com/hop-top/eva/commit/331a9a86ec29ac9bd41133924b217cfa4a54b0ad))
* **core:** add scripted multi-turn conversation replay and per-turn evaluation ([a6e558a](https://github.com/hop-top/eva/commit/a6e558acce1471d2a41a712c11f3403f526895c6))
* **core:** add structured JSON judge verdicts, N/A handling, and bounded retries ([1b807ea](https://github.com/hop-top/eva/commit/1b807ea5f09c21597e41444882b4b8730138094d))
* **core:** append-only datasets with per-case content hash ([fbcd3ae](https://github.com/hop-top/eva/commit/fbcd3ae20ee5d88607c655a7c4442a26a89adb12))
* **core:** async runner with semaphore concurrency ([4c6e245](https://github.com/hop-top/eva/commit/4c6e245ef1858a2f9198750cec5c3d3544e125cd))
* **core:** configurable allow/block entity classes on no_pii ([07fd766](https://github.com/hop-top/eva/commit/07fd76665062cd0a114ac0f81805d9d51ef6f0f2))
* **core:** contract YAML loader with validation ([f2c420b](https://github.com/hop-top/eva/commit/f2c420bf8824720678a508eda9d9d25332558c12))
* **core:** dataset loader — YAML and JSONL formats ([d2f13ac](https://github.com/hop-top/eva/commit/d2f13ac91639329f917d7cafa84d0817881867ab))
* **core:** deterministic evaluators — contains, regex, json_schema, no_pii ([a9ceba7](https://github.com/hop-top/eva/commit/a9ceba737a6c8cdd10cc571fb0033be1778e2630))
* **core:** gate dataset judges per case and add tool expectation fields ([d5e5313](https://github.com/hop-top/eva/commit/d5e5313eb5ac253ad0735b31d8b0ec667c042a38))
* **core:** honor field scoping in regex and contains evaluators ([f9dcee3](https://github.com/hop-top/eva/commit/f9dcee3e8077f94a42747691691e53efc84a7afe))
* **core:** judge endpoint settings, contract-mode judge skip ([9088287](https://github.com/hop-top/eva/commit/908828748c209b5c3e389ff9c791d7f5e7000e30))
* **core:** persist evaluator_judge usage records across dataset, contract, and gateway runs ([a4d8f9c](https://github.com/hop-top/eva/commit/a4d8f9cc4ca8b4b2f0a8a7ec0cbe47df8dd8f3e7))
* **core:** Phase 2 adapter layer — config, ABCs, storage, state, otel ([99e0ae9](https://github.com/hop-top/eva/commit/99e0ae91a8daa5730abb3e4625791d3b13d0d332))
* **core:** pluggy hook system — before_eval, run_eval, after_eval ([1ff07b9](https://github.com/hop-top/eva/commit/1ff07b98ffd76a654d1e2ab0b6172a7efb63a784))
* **core:** plugin loader — file-based and entry_points ([9b3ade8](https://github.com/hop-top/eva/commit/9b3ade89c5640a291c6ccc20a99b03f4748342b9))
* **core:** register multi-turn judges in built-in registry and skip gating ([51908cc](https://github.com/hop-top/eva/commit/51908ccfa6efc525f4e9e3fb91e7932e19d50f86))
* **core:** SQLite storage adapter via SQLModel ([ddfae5c](https://github.com/hop-top/eva/commit/ddfae5c8d2e271fc931449ab2709d7c78bcbcfc7))
* **core:** support per-case criteria in criteria_judge and async run_eval hooks ([29530c2](https://github.com/hop-top/eva/commit/29530c297190ed50fcbb7fd8de3db3a15e900695))
* **core:** unify ConversationDataset and ConversationTestCase with Dataset ([9de64d6](https://github.com/hop-top/eva/commit/9de64d6dba39b8c604bb56839075d5ee2db0743e))
* **dataset:** import public benchmark sets into append-only datasets ([2d1cf4e](https://github.com/hop-top/eva/commit/2d1cf4e9e0d4019045f58d90a0ef380edbc26ab1))
* **ee:** T-0054 — sliding window rate limiting per API key (Redis-backed) ([3f06d2d](https://github.com/hop-top/eva/commit/3f06d2d1482aa59aa1f871c2390f3af35c448560))
* **eval:** call_rules evaluator over the tool-call log ([4bb449d](https://github.com/hop-top/eva/commit/4bb449d81c1c97cc401b7e37d84d4d3f07059131))
* **evaluators:** any_of groups in call_rules ([3b977bb](https://github.com/hop-top/eva/commit/3b977bb9d1e631ec7dfb2ea11c2185e4c5e8dcba))
* **evaluators:** code_tests require_isolation opt-in ([4ccdce9](https://github.com/hop-top/eva/commit/4ccdce9fde2d9f680ccdea909d52aac59d77591e))
* **evaluators:** code_tests stdin/stdout mode ([b69f26a](https://github.com/hop-top/eva/commit/b69f26a76d34ceefa84a3c6bce71d286c538ea8d))
* **evaluators:** ifeval_check ([fee9000](https://github.com/hop-top/eva/commit/fee9000c2673168e1d08fdfe102b21b8791ad6d1))
* **evaluators:** isolate code_tests subprocess ([b4d7089](https://github.com/hop-top/eva/commit/b4d70892ad062990e90858925ee18abcc96fa046))
* **evaluators:** key_facts per-case required/forbidden fact coverage ([9511c24](https://github.com/hop-top/eva/commit/9511c2472effc83f007dceec2b92b4c93f2bbf44))
* **evaluators:** key_facts score is true coverage; threshold drives pass ([321ef67](https://github.com/hop-top/eva/commit/321ef67ec59981cb51c5dc86273751daad83e0d5))
* **evaluators:** P1+P2 expansion — 25 evaluators + registry sweep + prose-assertion mode override ([#2](https://github.com/hop-top/eva/issues/2)) ([b825776](https://github.com/hop-top/eva/commit/b825776aadea972ce6c481fee99787980d469c5a))
* **evaluators:** per-case call_match override in tool_call_match ([77f8e62](https://github.com/hop-top/eva/commit/77f8e623234fe78de2fc5357995585a9cf3875cd))
* **evaluators:** tool_call_match compares tool-call log to expected calls ([0a13302](https://github.com/hop-top/eva/commit/0a1330231903b22490ca284f6c2a5e30c8bf7401))
* **evaluators:** wire builtins + LLM judges into dataset mode ([5c021d8](https://github.com/hop-top/eva/commit/5c021d81ec2e254aa3a39cf7239853af5ca650da))
* **importers:** bfcl tool-calling source ([7433fcb](https://github.com/hop-top/eva/commit/7433fcbabd941518d2a30cfffb6750bc30dcd8d2))
* **importers:** enable ifbench source ([2a3ad2a](https://github.com/hop-top/eva/commit/2a3ad2aa4506be9207a82b5d32934d7df3857d10))
* **importers:** ifeval source; ifbench registered, refused ([d173358](https://github.com/hop-top/eva/commit/d173358f0fd015c6fe0439e3e913cf459b2b2c06))
* **observability:** version gateway contracts by content; show in invocations ([31412b8](https://github.com/hop-top/eva/commit/31412b849f5ea8813099534e9b6035b5044ac6dc))
* **plugins:** eva-a2a — A2A Agent Card JSON to Eva contract YAML importer ([20f2075](https://github.com/hop-top/eva/commit/20f20757000cf1f9ae291f6ed57611bb9c01fd7a))
* **plugins:** eva-agntcy — ACP manifest endpoint + OASF local registry ([77d5143](https://github.com/hop-top/eva/commit/77d5143a4c3cd3a13ae6507e43cb495de37d50f7))
* **plugins:** eva-mcp — MCP server manifest JSON to Eva contract YAML importer ([b61c066](https://github.com/hop-top/eva/commit/b61c06660551db80fd714eef3c663e2b5170a809))
* **plugins:** eva-otlp — OTLP trace exporter wrapping opentelemetry-sdk ([c28a7ac](https://github.com/hop-top/eva/commit/c28a7acb0964c3969c3d8f20b08cbd9c7af592f1))
* **plugins:** eva-postgres — PostgreSQL storage adapter via SQLModel ([3347a5c](https://github.com/hop-top/eva/commit/3347a5c993f671d5628d599a3c02315abfeb90e6))
* **results:** compare two targets on shared cases ([958e1c6](https://github.com/hop-top/eva/commit/958e1c6c5d659bf4d71b29700c64b16f79974b00))
* **results:** per-case results per target, list/export/import ([110804c](https://github.com/hop-top/eva/commit/110804ca39b6d59c1fdf91e1ea3d8ed129c7b9c1))
* **run:** --missing runs only cases a target has no result for ([5a7fbfd](https://github.com/hop-top/eva/commit/5a7fbfd48e552034f8a0f58af567b345abd0321e))
* **run:** chat targets + code_tests/final_answer/exact_match evaluators ([8db9ca5](https://github.com/hop-top/eva/commit/8db9ca5f8509044da23904530f632f74ff1851dc))
* **runner:** concurrency modes, otel adapter, evaluator config wiring ([523927f](https://github.com/hop-top/eva/commit/523927f240b496c5d5bc1ba38a56b22796564947))
* **runner:** store case retrieval_context as retrieval artifact ([f18b660](https://github.com/hop-top/eva/commit/f18b660477dffb63b567da29063d32d59d46d58c))
* **run:** per-category pass counts and --since accuracy ([3ca25a6](https://github.com/hop-top/eva/commit/3ca25a61e67ceb08e2283f5dac2b1b56c9a85ba9))
* **run:** preflight gate and target-error breaker ([0941e07](https://github.com/hop-top/eva/commit/0941e07ddb29285b3bb26f37dbf3dc50e646a3fb))
* **server:** add multi-turn judge support on gateway endpoints ([d30ff37](https://github.com/hop-top/eva/commit/d30ff3762298b49b0c52ed1d3879afae3a27a87d))
* **server:** ARQ async eval task + worker settings (requires Redis for production use) ([26331ab](https://github.com/hop-top/eva/commit/26331aba712c413d78d7b4b1cba377d08a8c245f))
* **server:** async HTTP proxy forwarder ([805dd31](https://github.com/hop-top/eva/commit/805dd31d6152e5a367720ffd1556e4e8f275ba02))
* **server:** contract registry — load, reload, directory scan ([0ce237e](https://github.com/hop-top/eva/commit/0ce237e64c94e00082f554d138b1180f584e971e))
* **server:** contract registry hot-reload via watchfiles ([32f6710](https://github.com/hop-top/eva/commit/32f67108938313da641eb795aa25717c51741362))
* **server:** FastAPI app scaffold with /health endpoint ([6dd7811](https://github.com/hop-top/eva/commit/6dd78118448d3c9902d681c2b613e12a42f30a9f))
* **server:** inline response evaluator — runs contract evaluators, returns violations ([1f0fec1](https://github.com/hop-top/eva/commit/1f0fec1daddf193c46af9aac5cee640e97e1d592))
* **server:** judge evaluators in the gateway via contract prompt_field ([1e70778](https://github.com/hop-top/eva/commit/1e70778d294c05de81fc4197ea8979d484165ef0))
* **server:** OTEL span instrumentation — noop fallback when opentelemetry not installed ([d3a5d30](https://github.com/hop-top/eva/commit/d3a5d30d1e03584f3143832140002b8a3f986b25))
* **server:** POST /v1/contract/evaluate scores supplied output ([5744639](https://github.com/hop-top/eva/commit/57446391668f26029b5be3f056aa6f2dd8f162be))
* **server:** POST /v1/proxy — forward, evaluate, retry, structured response ([3d7ca6b](https://github.com/hop-top/eva/commit/3d7ca6b4b732cee41b7bbfc0008bee1aacb64fd8))
* **server:** request body JSON Schema validation ([7d80c28](https://github.com/hop-top/eva/commit/7d80c284de04e15923287197e5ebff2d60c8771c))
* **server:** retry engine — hint injection, backoff, RetryExhausted on max attempts ([fd481a6](https://github.com/hop-top/eva/commit/fd481a622f4cd64746f1c330e22709986ef2fe08))
* **server:** T-0053 — ApiKeyMiddleware with X-Eva-Key header auth ([c2bd0c8](https://github.com/hop-top/eva/commit/c2bd0c825b0bad90b1ed196303a03f5f7308951c))
* **server:** T-0090 — extend create_app() with middleware_factories hook ([6c8336a](https://github.com/hop-top/eva/commit/6c8336adc22095eb22e55478e9c486ceee275e7b))


### Bug Fixes

* **action:** install hop-top-eva, not unrelated eva dist ([1d3db73](https://github.com/hop-top/eva/commit/1d3db739b04ae4d6902d4b428207fe53d0ce5fcc))
* **cli:** honor --timeout-s and wrap httpx errors for URL targets ([b3f6f88](https://github.com/hop-top/eva/commit/b3f6f88b85f9bc46e53863142f71d9631eb35932))
* **cli:** parse JSON output envelope for single-turn HTTP URL targets ([39050cf](https://github.com/hop-top/eva/commit/39050cf48aa12153afab8fa488b6995863cc09eb))
* **cli:** read version from hop-top-eva dist metadata; add --version ([4b6864b](https://github.com/hop-top/eva/commit/4b6864b27606417a002ca98c4207384fce83af15))
* **cli:** refuse annotate add for unknown invocation ([58c5634](https://github.com/hop-top/eva/commit/58c563475b567844f61320de0f2b5d07b79474bd))
* **cli:** version from package metadata ([abfa241](https://github.com/hop-top/eva/commit/abfa241369a163fe2f27b1f0a99a5427d04819bf))
* **compare:** show unpriced cost as unknown, not $0 ([3951505](https://github.com/hop-top/eva/commit/3951505f41722c3ef57e57b45e0f75e46646ec0a))
* **contract:** report invalid evaluator config, not "no judge model" ([1435616](https://github.com/hop-top/eva/commit/1435616b008a9777f6558a2cfd1ef4a12a514bbe))
* **core:** catch judge errors per case in dataset runner ([2abd7f4](https://github.com/hop-top/eva/commit/2abd7f418e555c5eaa7ac42ccbd0e979f7107b2f))
* **core:** evaluate prose_assertion judges asynchronously with configured adapter ([0b119ce](https://github.com/hop-top/eva/commit/0b119ce0abb01431e43520c28e1d5768bd0f22eb))
* **core:** store timezone-aware UTC datetimes ([2e9cc76](https://github.com/hop-top/eva/commit/2e9cc7643c7e5049199a08c07098aa88e643aee9))
* **dataset:** tool_choice check on the case model; tools, tool_choice, stdio in case hash ([f40b2ee](https://github.com/hop-top/eva/commit/f40b2eeb8a65150d6adab78aa3a4b5f93d18cad1))
* **evaluators:** judge tool evaluators read ToolCallEvent objects ([c773fac](https://github.com/hop-top/eva/commit/c773faca28a535ffe3b858575cdff9f009df88c0))
* **evaluators:** key_facts threshold applies in contract mode and gateway ([bdc2370](https://github.com/hop-top/eva/commit/bdc23705e313b5811f054f1b38072336e3f1a4b8))
* **evaluators:** omit judge temperature when model rejects it ([65fcf27](https://github.com/hop-top/eva/commit/65fcf274b8436154edd938670cee82f7f6e65370))
* **evaluators:** separate evaluator setting from pass mode ([934b33d](https://github.com/hop-top/eva/commit/934b33d915d0a9b5277a5d18fb04fb57bd7d3589))
* **evaluators:** tool_call_match malformed args never match ([d76e624](https://github.com/hop-top/eva/commit/d76e624cc9e0ba58ec0b7e7baa577dc0fedfdc64))
* **evaluators:** validate config types at build, naming the key ([c275547](https://github.com/hop-top/eva/commit/c275547f08578d85c2bee96cd846fbf7872c7606))
* **gateway:** record gateway traffic under eva serve ([08949a0](https://github.com/hop-top/eva/commit/08949a0aebe11c680e438bb4af22043fe92e8c67))
* merge Phase 2 branches — resolve pyproject conflicts, fix runner.concurrency attr, add litellm dep ([261f4b4](https://github.com/hop-top/eva/commit/261f4b4711d1339929e3aded803b6fb34029ebbb))
* **observability:** apply redaction, size cap; add store prune ([4a3be5c](https://github.com/hop-top/eva/commit/4a3be5cdf3cef8376e0a3bf771d0ad7f266162b3))
* **packaging:** skip private ee submodule on recursive git updates ([9f84ca6](https://github.com/hop-top/eva/commit/9f84ca6b1015a5cd317cebe6645545896abf1112))
* **plans:** Phase 1 — conftest, markers, entry-points, dep strategy, test layout ([f436d3b](https://github.com/hop-top/eva/commit/f436d3ba5693069bcfea0debd807f6403ba7f245))
* **plans:** Phase 2 — conftest fixtures, parametrize evaluators, marker declarations ([121cd59](https://github.com/hop-top/eva/commit/121cd59a626a9a8ea5c3691d580d5eaf93c647e0))
* **plans:** Phase 3 — pytest markers, py.typed for server, entry-point note ([8003757](https://github.com/hop-top/eva/commit/800375771ed4b387a812c7a394805be5448dc350))
* **plans:** Phase 4 — conftest upgrade, strict-markers for smoke tests ([2e64937](https://github.com/hop-top/eva/commit/2e64937f7cd9f3a8550e79c21f2349386720ba0b))
* **plugins:** depend on hop-top-eva, not unrelated eva dist ([a7ccff1](https://github.com/hop-top/eva/commit/a7ccff12f6a9dc797da8b1f30b3d4a7f0c8bbe4f))
* **plugins:** pin psycopg2 driver for bare postgresql urls ([ae74b45](https://github.com/hop-top/eva/commit/ae74b456379eadd4f3b9c055cc02edc3ff3017e6))
* **postgres:** persist Run.skipped in eva_runs ([73aa79c](https://github.com/hop-top/eva/commit/73aa79c70dc6523cc5f222afa0169af34994d37a))
* **runner:** fail dataset run on invalid evaluator config ([f56995d](https://github.com/hop-top/eva/commit/f56995df9f0e5939add296414ceb07352a5a4008))
* **runner:** not-applicable result from async dataset evaluators no longer crashes the run ([652b65d](https://github.com/hop-top/eva/commit/652b65d922c8127ffa14dd4489565f1cb6987720))
* **run:** per-category figures cover scored cases only ([1d46268](https://github.com/hop-top/eva/commit/1d462683cca613471aa1fa5677afa2fec963b4fc))
* **server:** apply api-key auth to gateway routes when key store set ([77a2bbf](https://github.com/hop-top/eva/commit/77a2bbf74c4bd8a9698e7bcc912982ba6939f154))
* **server:** gateway version from package metadata ([e635e66](https://github.com/hop-top/eva/commit/e635e665de202d6fa3e7c547d7277d1196a32a9d))
* **server:** reject empty prompt on contract evaluate ([f85a787](https://github.com/hop-top/eva/commit/f85a7878860467b7e4ce0072506c536448da9756))
* **serve:** stop whole server when a worker cannot build its app ([cad6a06](https://github.com/hop-top/eva/commit/cad6a0672eff9e8f7092cebe11b3d3f868b3dd79))
* **storage:** persist Run.skipped in sqlite store ([f9c4ec0](https://github.com/hop-top/eva/commit/f9c4ec0135742254736db384105983038343c8b5))
* **usage:** store estimated cost on run and gateway usage rows ([d55abfb](https://github.com/hop-top/eva/commit/d55abfba41594e927ccccd06950662f09c9e7335))


### Documentation

* A2A + MCP integration guide ([7e9cc3a](https://github.com/hop-top/eva/commit/7e9cc3a07fe7d378af64822053c017a25b8f3bf1))
* **action:** GitHub Action usage guide ([a4c00dd](https://github.com/hop-top/eva/commit/a4c00dd4a5c6f1fc679e68384263f5e9e2f2ad8b))
* **agents:** drop task id from branch convention ([5125768](https://github.com/hop-top/eva/commit/51257684f25d0806704cdf01494aef9d0756fe2c))
* **agents:** repos, paths, cloud service, phases 1-5 complete ([f293442](https://github.com/hop-top/eva/commit/f2934420291c6a7034b624eeffe8578fc4890782))
* **chat:** tool hook and before chains ([c72d09a](https://github.com/hop-top/eva/commit/c72d09a30c67964a8ad7b66bd434b79ef6ffd42f))
* cli + dataset refs ([958e1c6](https://github.com/hop-top/eva/commit/958e1c6c5d659bf4d71b29700c64b16f79974b00))
* cli-reference runs section, exit codes. ([08834bb](https://github.com/hop-top/eva/commit/08834bb5fb1e6b7c95d33905c8286ffe06e41f7f))
* cli-reference, llm-evaluators ([fefea88](https://github.com/hop-top/eva/commit/fefea88fbdf40d7254b5f72e6d27c91c7c488556))
* config row, residual-risk text ([4ccdce9](https://github.com/hop-top/eva/commit/4ccdce9fde2d9f680ccdea909d52aac59d77591e))
* contract-mode behaviour ([bdc2370](https://github.com/hop-top/eva/commit/bdc23705e313b5811f054f1b38072336e3f1a4b8))
* contract-mode cookbook for captured CLI output ([e3935be](https://github.com/hop-top/eva/commit/e3935be507d0bb3e6b160b679fda079bb61aa24b))
* **contrib:** CONTRIBUTING.md + .gitmodules stub + submodule setup guide ([8dca83c](https://github.com/hop-top/eva/commit/8dca83cdffa21ecaaa4f28bc9a6e4f9f8c03eb67))
* **core:** document field option for regex and contains ([6d037ad](https://github.com/hop-top/eva/commit/6d037ad93bfdae119af7f3dfdb5f0293399372f2))
* data model, cli reference; tests incl. prune coverage ([31412b8](https://github.com/hop-top/eva/commit/31412b849f5ea8813099534e9b6035b5044ac6dc))
* dataset versions intentionally unwritten; per-case results carry case hash ([ab3ada1](https://github.com/hop-top/eva/commit/ab3ada157968ae487cfa1d8eb8409820844f1d3e))
* **dataset:** importer sources, licences, sampling, exit codes ([46855e6](https://github.com/hop-top/eva/commit/46855e6460983f7cc81e8134edf70016315051e2))
* dependency trust analysis via rsx — scores, risks, mitigations ([7963dcc](https://github.com/hop-top/eva/commit/7963dcc95eff9aa09d35c2012d197fb6e2196655))
* deployment guide — Docker, Compose, env vars, production checklist ([91a7aad](https://github.com/hop-top/eva/commit/91a7aad05dbde35aff0301efddb84be3a017ad6c))
* document LLM-judge verdicts, criteria_judge, repeat pass@k, and multi-turn evaluation ([b08b769](https://github.com/hop-top/eva/commit/b08b76951e892c59ecc32aba44dcf7079ee893cd))
* drift detection guide — eva drift report command and use cases ([8328eb8](https://github.com/hop-top/eva/commit/8328eb8802a2fa52b05412ebeb6ab269fd6bb68b))
* drop env variables no code reads ([00dc17b](https://github.com/hop-top/eva/commit/00dc17b1d1f8ca5c53c5f1b12c2c1acf59e56a6e))
* drop unread EVA_STORAGE; document annotate add exit 1 ([6c267b1](https://github.com/hop-top/eva/commit/6c267b1659f7149c8481cae291cf9b555295fc3d))
* **ee:** EE repo init procedure + ee/ placeholder ([ce7eebf](https://github.com/hop-top/eva/commit/ce7eebf3bd6281d523b439371fc7cdf0cddc3a2a))
* eva serve command reference ([65ccb06](https://github.com/hop-top/eva/commit/65ccb06f5ead541978d27a7a6d166438da62aeb8))
* **eval:** tool_replies, call_rules and stepwise example ([a715087](https://github.com/hop-top/eva/commit/a7150874d56ba7856202f662a064f5d12de5af00))
* evaluators, dataset, cli reference ([fee9000](https://github.com/hop-top/eva/commit/fee9000c2673168e1d08fdfe102b21b8791ad6d1))
* **evaluators:** call_rules any_of groups ([d31a605](https://github.com/hop-top/eva/commit/d31a6057125a8b9dea3445c30a71f5617ae4e308))
* exit codes ([58c5634](https://github.com/hop-top/eva/commit/58c563475b567844f61320de0f2b5d07b79474bd))
* Gateway API reference ([6fb6699](https://github.com/hop-top/eva/commit/6fb6699d313e1faab93ad27209ea74c05ac19c34))
* gateway-api, llm-evaluators, contract-yaml-reference, serve-reference ([1e70778](https://github.com/hop-top/eva/commit/1e70778d294c05de81fc4197ea8979d484165ef0))
* **importers:** bfcl, ifeval, ifbench sources ([8557d4c](https://github.com/hop-top/eva/commit/8557d4c7a67503f41265695cc934ecb4e067f450))
* isolation + residual risk ([b4d7089](https://github.com/hop-top/eva/commit/b4d70892ad062990e90858925ee18abcc96fa046))
* key_facts evaluator and metadata.key_facts case shape ([38dddc1](https://github.com/hop-top/eva/commit/38dddc1254dead2a06ebf55ceb6db91d0d0c17fe))
* link CLI-output contracts to the evaluate route ([64e77f5](https://github.com/hop-top/eva/commit/64e77f5a58bfddd8b4988b69141a0b98e735760b))
* link dataset importers from the dataset and CLI references ([c53dce4](https://github.com/hop-top/eva/commit/c53dce46a758f74da8b6962b431d1a5551b302ec))
* move domain evaluators to ecosystem, out of Phase 4 scope ([d188f95](https://github.com/hop-top/eva/commit/d188f95dbc330a1458e4a743ef9eae619c71258b))
* name flo for exec-step output, drop tracker references ([18d9475](https://github.com/hop-top/eva/commit/18d947551cb2193edb5b77167dc33ebb99498a82))
* **observability:** data model, observe commands, tool-event emission ([a3a4c68](https://github.com/hop-top/eva/commit/a3a4c687fc9a5bf28d8251b18ca3f5b0b4e01de2))
* **observability:** state that eva serve records no gateway traffic yet ([2559c89](https://github.com/hop-top/eva/commit/2559c89e47908f62c6fdf3c5902dd6de5c6b56c6))
* official plugins guide — eva-postgres, eva-otlp, eva-a2a, eva-mcp ([79eb619](https://github.com/hop-top/eva/commit/79eb61987f650071cae850dc44230522ad64dcd9))
* pass rule, summarisation example ([321ef67](https://github.com/hop-top/eva/commit/321ef67ec59981cb51c5dc86273751daad83e0d5))
* **personas:** define 4 personas + user stories (US-001–US-020) ([d384cda](https://github.com/hop-top/eva/commit/d384cda72276bec2c0f672b6ef968c068c17896e))
* Phase 1 core foundation technical documentation and user manual ([aa458ca](https://github.com/hop-top/eva/commit/aa458cafc2345006c79a0fa4911dd82fd7e68de6))
* Phase 1 implementation plan — Core Foundation ([f30f78b](https://github.com/hop-top/eva/commit/f30f78b4d9d8b68e1c2e53eb2573c478569210ca))
* Phase 2 implementation plan — Core Power ([2c88b5b](https://github.com/hop-top/eva/commit/2c88b5b791423a3df5e4102c301bbf0cbe079c2b))
* Phase 3 implementation plan — Server and Plugins ([db150cd](https://github.com/hop-top/eva/commit/db150cd3c57c20768bb42647c91d671311dad0fd))
* Phase 4 implementation plan — Hardening and Ecosystem Plugins ([7717de7](https://github.com/hop-top/eva/commit/7717de75b71763ef1f4e081f6c747be42a0ac986))
* **phase4:** CE/EE split — label tasks, add middleware hook task, update plan ([55419b6](https://github.com/hop-top/eva/commit/55419b6c3a506ab0812dd45b2e6633a2b59c0e98))
* **phase5:** packaging + pre-release plan — alpha/beta gates, dual licensing, R2 private PyPI ([2f4271c](https://github.com/hop-top/eva/commit/2f4271ce44c51507aab9885160a3d31c4a432d39))
* **plan:** eva invite command — invite codes, share, signup, worker endpoints ([07005fa](https://github.com/hop-top/eva/commit/07005fabc0cc74078f0cd893731caee17a0a9a00))
* **plugins:** postgres timestamp and session time zone requirements ([66bad23](https://github.com/hop-top/eva/commit/66bad2305b15f4bd3a433ed638bb78929a795d51))
* point agent cheatsheet, README, AGENTS at bundled skill ([63397f2](https://github.com/hop-top/eva/commit/63397f287ca93ca26f089b7125d8972fb53249f9))
* **readme:** normalize project status ([1d40617](https://github.com/hop-top/eva/commit/1d406172294dda41dddc1cef6c84ed0fc0689d21))
* refused starts; drop unread EVA_CONTRACTS_DIR, OTEL_EXPORTER_OTLP_ENDPOINT rows from serve reference ([cad6a06](https://github.com/hop-top/eva/commit/cad6a0672eff9e8f7092cebe11b3d3f868b3dd79))
* **release:** add CHANGELOG — 0.1.0a1 covering phases 1–4 ([b8ec200](https://github.com/hop-top/eva/commit/b8ec200ab645fec7b71b5ce739a0ae8376bf0740))
* **release:** add README — quickstart, concepts, badges ([93223ee](https://github.com/hop-top/eva/commit/93223eeb8fa0e9e40177396d11a54ba08189b5b5))
* **release:** alpha GitHub release runbook ([9eade0e](https://github.com/hop-top/eva/commit/9eade0e84e8405dafbdc0ddc8f16b6d85c8e2836))
* replace initial plan with validated architecture design ([968c4c2](https://github.com/hop-top/eva/commit/968c4c2d955999c5d102eb189e9c4f57454cd466))
* retry and self-healing reference ([b60c9d2](https://github.com/hop-top/eva/commit/b60c9d2530d6c12d7d1b596374fba37fe3d70e20))
* **run:** preflight gate, --no-preflight, exit 4, stopped-run output ([3379075](https://github.com/hop-top/eva/commit/3379075e2aa29588cb124727281c312ba065d722))
* security guide — API keys, rotation, exempt paths, HTTPS ([9dea0a5](https://github.com/hop-top/eva/commit/9dea0a5cbc287b6c706c328e97f1f7d11348f001))
* self-hosted judge example ([9088287](https://github.com/hop-top/eva/commit/908828748c209b5c3e389ff9c791d7f5e7000e30))
* **server:** caller-side guide for POST /v1/contract/invoke ([34b6462](https://github.com/hop-top/eva/commit/34b6462a4c4965d449e9134e30cf9d5ac2e5fb58))
* **server:** document POST /v1/contract/evaluate ([807728c](https://github.com/hop-top/eva/commit/807728cbd33c791f97ed7060306c6f1a29ae7e20))
* **server:** eva serve key-store requirement and --no-auth ([79a8aee](https://github.com/hop-top/eva/commit/79a8aeef7bd28595d12e5e8db34d1113eda8586b))
* **skill:** rewrite eva skill for agents; cover benchmarks and config errors ([c73a506](https://github.com/hop-top/eva/commit/c73a506cd2c25fcf98b693788dc8c3a28e526d86))
* stdio section ([b69f26a](https://github.com/hop-top/eva/commit/b69f26a76d34ceefa84a3c6bce71d286c538ea8d))
* stored schema versions for run storage ([70d303b](https://github.com/hop-top/eva/commit/70d303b0fd909978ebd72550649a7e155703598a))
* T-0059–T-0063 — Phase 2 doc set ([f8b897c](https://github.com/hop-top/eva/commit/f8b897c2d3cc0864a45184ad70c412dcac945cc0))
* tool_call_match reference, sample dataset, e2e ([06e7264](https://github.com/hop-top/eva/commit/06e72644a37f7c3e92cb58fa3e27fe6c198c59bc))
* tools per case; tool-call log shape. ([c606c82](https://github.com/hop-top/eva/commit/c606c82fb0b0273fa7c0e2b828c5f0b7ec0f3e10))
* update private PyPI refs to eva-pkg worker URL ([758afdd](https://github.com/hop-top/eva/commit/758afdd0c5dbc4186f5d3b7ce4a935bdfcbff57d))

## [Unreleased]

### Fixed
- `prose_assertion` judge: omit `temperature` for models that reject it
  (e.g. `claude-opus-5-5`); `judge_temperature` in report metadata records
  the value actually sent. Docs now state the judge comes from
  `EVA_JUDGE_MODEL` / `judge.model`.

## [0.1.0a1] - 2026-03-09

### Added — Phase 1: Core Foundation
- Contract YAML spec + loader
- Evaluators: `contains`, `regex_match`, `json_schema_valid`, `no_pii`
- CLI: `eva init`, `eva run`, `eva contract validate`, `eva contract diff`
- SQLite storage adapter, OTEL adapter stubs
- Plugin system via pluggy

### Added — Phase 2: Core Power
- LLM-as-judge evaluator (litellm backend)
- Concurrency modes: async, sync, threaded
- Redis state adapter
- OTEL exporter adapter
- `eva contract diff` rich TUI output

### Added — Phase 3: Server + Plugins
- FastAPI gateway: `eva serve`, `POST /v1/proxy`, `POST /v1/contract/invoke`
- Contract registry + hot-reload (watchfiles)
- Request schema validation middleware
- Retry + self-healing engine with hint injection
- ARQ async evaluation queue
- Official plugins: `eva-postgres`, `eva-otlp`, `eva-a2a`, `eva-mcp`

### Added — Phase 4: Hardening
- API key authentication middleware (`X-Eva-Key`)
- Drift detection: `eva drift report` CLI
- EE: rate limiting (sliding window, Redis)
- EE: webhook emission on violations
- EE: `eva-agntcy` plugin (ACP manifest, `/.well-known/agent.json`)

[0.1.0a1]: https://github.com/hop-top/eva/releases/tag/v0.1.0a1
