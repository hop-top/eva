# `eva serve` — Command Reference

Start the Eva gateway server.

---

## Synopsis

```
eva serve [OPTIONS]
```

---

## Flags

| Flag | Type | Default | Description |
|------|------|---------|-------------|
| `--host` | `str` | `0.0.0.0` | Bind address |
| `--port` | `int` | `8080` | Bind port |
| `--contracts-dir` | `path` | `contracts/` | Directory of contract YAML files to load |
| `--reload` | `bool` | `false` | Enable hot-reload (dev mode; forces `workers=1`) |
| `--workers` | `int` | `1` | Number of uvicorn worker processes |
| `--no-auth` | `bool` | `false` | Serve without API-key authentication. Required when no key store (`EVA_REDIS_URL`) is configured; prints a warning at every start |
| `--db` | `path` | `.eva/state.db` | SQLite file the gateway records invocations in; the same file `eva invocations`, `eva failures` and the other query commands take with `--db` |
| `--help` | — | — | Show help and exit |

---

## Environment Variables

| Variable | Description |
|----------|-------------|
| `EVA_REDIS_URL` | Redis connection URL — the API key store. Required unless `--no-auth` is passed |
| `EVA_NO_AUTH` | Set by `--no-auth` for worker and reload processes. Internal; do not set it yourself |
| `EVA_SERVE_CONTRACTS_DIR` | Set by `eva serve` for worker and reload processes (contracts directory). Internal; do not set it yourself |
| `EVA_SERVE_DB` | Set by `eva serve` for worker and reload processes (absolute path of the state db). Internal; pass `--db` instead |
| `EVA_SERVE_STATE_DIR` | Set by `eva serve` for worker and reload processes (marker directory a child uses to report a failed start). Internal; do not set it yourself |
| `EVA_SERVE_RELOAD` | Set by `eva serve --reload`. Internal; do not set it yourself |

> Note: Eva reads `EVA_REDIS_URL` at import time (`server/auth.py`). Set before
> launch; hot-reload does not re-read it.

---

## Startup Sequence

1. Parse CLI flags.
2. Check auth: no key store and no `--no-auth` prints an error naming both
   remedies on stderr and exits `2` before binding a port. With `--no-auth`,
   print a warning on stderr that the gateway is unauthenticated.
2a. Check the judge configuration (see [Judge configuration](#judge-configuration)).
3. Construct `ContractRegistry`.
4. Scan `--contracts-dir` — load each `*.yaml` file as a `Contract`.
5. Log: `Loaded N contract(s) from <dir>` (or warning if dir missing).
6. Open the state db (`--db`, default `.eva/state.db`; created with its
   tables if missing) and log `Recording gateway invocations in <path>`.
   Done once in the launching process, before any worker starts.
7. Single process: call `create_app(registry=registry, storage=storage)` and hand
   the app to `uvicorn.run(...)`. With `--workers` > 1 or `--reload`, uvicorn needs an
   import string: it gets `server.app:create_serve_app` (a factory) and each worker or
   reload process builds its own app, loading contracts from the same directory and
   opening the same db.

> When `--reload` is set, `workers` is forced to `1` regardless of the flag value.

---

## Recording gateway traffic

`POST /v1/proxy` and `POST /v1/contract/invoke` record each answered request
(pass or violation) in the state db, with `source` `gateway_proxy` and
`contract_invoke`; `POST /v1/contract/evaluate` records nothing. With
`--workers`, all workers write to the one file. Read the rows back with
`eva invocations show --id <id>` and `eva failures list`, adding `--db <path>`
when `eva serve` was started with `--db`. Tables, fields and sampling:
[Gateway traffic](observability-data-model.md#gateway-traffic).

```
eva serve --no-auth --db /var/lib/eva/gateway.db
eva failures list --db /var/lib/eva/gateway.db
```

---

## Judge configuration

Contracts with LLM-judge evaluators are scored by one judge per process, built
at start from `EVA_JUDGE_MODEL` / `EVA_JUDGE_BASE_URL` (env) or the `judge:`
section of `eva.yaml` in the working directory. With no model configured the
gateway starts normally and judge evaluators are skipped per request (see
[Judge evaluators in the gateway](llm-evaluators.md#judge-evaluators-in-the-gateway)).

A judge configuration that cannot be built stops the start, in every serve mode
(single process, `--workers`, `--reload`): the error prints on stderr and the exit
code is `2`, before a port is bound.

```
Error: judge.api_key_env 'MY_JUDGE_KEY' is not set in the environment
```

### Refused starts

A refused start binds no port and leaves no process running, in every serve
mode. Refusals: a judge configuration that cannot be built, an invalid
`observability:` setting in `eva.yaml`, and no key store without `--no-auth`.
Each prints on stderr and exits `2` before uvicorn starts.

With `--workers` or `--reload`, the launching process builds the app once,
through the same factory the workers use, before it starts any of them. If a
worker (or the first reload child) still cannot build its app, the whole server
stops: the error prints, every child is terminated, and the exit code is `2`.
Under `--reload`, a bad edit after the first successful start does not stop the
server; it waits for the next change.

---

## Example Invocations

`--no-auth` below means: no API-key check on any route (a warning prints at
every start). Without it, `eva serve` needs `EVA_REDIS_URL` (see
[Security](security.md)).

### Dev mode (hot-reload)

```
eva serve --no-auth --reload --contracts-dir ./contracts
```

### Production (multiple workers, key store)

```
EVA_REDIS_URL=redis://redis:6379/0 \
  eva serve --host 0.0.0.0 --port 8080 --workers 4 --contracts-dir /etc/eva/contracts
```

### Sidecar (loopback only, single worker)

```
eva serve --no-auth --host 127.0.0.1 --port 9090 --contracts-dir ./contracts
```

### Minimal (no contracts, health-check only)

```
eva serve --no-auth
```

> Starts with an empty registry; `/v1/contract/invoke` returns 404 (unknown
> contract) until contracts are loaded. `/health` responds immediately.

---

## Notes

- Workers > 1 incompatible with `--reload`; reload silently wins.
- `--no-auth` wins even when `EVA_REDIS_URL` is set.
- No TLS termination — place behind a load balancer or reverse proxy for HTTPS.
- Auth requires `EVA_REDIS_URL`; without it `eva serve` exits `2` unless `--no-auth` is passed.
