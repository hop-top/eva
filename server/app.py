# server/app.py — Eva Gateway FastAPI application
from __future__ import annotations
import os
import sys
from pathlib import Path
from typing import Any, Callable, Sequence

from fastapi import FastAPI
from importlib.metadata import version, PackageNotFoundError
from core.config import EvaConfig, find_and_load_config
from core.llm import build_llm_adapter
from core.storage import SqliteStorage
from server.auth import ApiKeyMiddleware, auth_enabled
from server.contracts.registry import ContractRegistry
from server.gateway.routes import (
    router as gateway_router,
    set_judge_adapter,
    set_registry,
    set_sample_rate,
    set_storage,
)

try:
    _VERSION = version("hop-top-eva")
except PackageNotFoundError:
    _VERSION = "0.0.0"


def create_app(
    registry: ContractRegistry | None = None,
    middleware_factories: Sequence[Callable] | None = None,
    config: EvaConfig | None = None,
    judge_adapter: Any | None = None,
    storage: Any | None = None,
) -> FastAPI:
    """Create and return the Eva Gateway FastAPI application.

    Args:
        registry: Optional contract registry to wire into gateway routes.
        middleware_factories: Optional list of Starlette/FastAPI middleware
            classes to mount on the app. EE and plugins use this hook —
            CE core is not modified.
        config: Optional pre-loaded EvaConfig. When None, config is
            discovered from eva.yaml in the working directory.
        judge_adapter: Optional pre-built judge adapter. When None, one is
            built from the judge settings (EVA_JUDGE_* env, ``judge:`` in
            eva.yaml); no model configured means judge evaluators are skipped
            per request. Raises JudgeConfigError when the settings cannot
            be built. One judge per process, shared by all requests.
        storage: Optional storage (e.g. SqliteStorage) the gateway records
            invocations in. When None, gateway traffic is not recorded.
    """
    cfg = config or find_and_load_config()

    _app = FastAPI(title="Eva — Enforcement & Validation for Agents", version=_VERSION)
    if registry is not None:
        set_registry(registry)
    if storage is not None:
        # Redaction and the size cap apply to everything the gateway records.
        if hasattr(storage, "set_observability"):
            storage.set_observability(cfg.observability)
        set_storage(storage)
    set_sample_rate(cfg.observability.sample_rate)
    set_judge_adapter(
        judge_adapter if judge_adapter is not None else build_llm_adapter(cfg)
    )
    _app.include_router(gateway_router)

    @_app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    for factory in middleware_factories or []:
        _app.add_middleware(factory)

    # With a key store configured, API-key auth is applied here so no gateway
    # route is reachable without it. Added last = outermost, so it runs before
    # any factory-supplied middleware (e.g. per-key rate limiting).
    if auth_enabled() and ApiKeyMiddleware not in (middleware_factories or []):
        _app.add_middleware(ApiKeyMiddleware)

    return _app


# Internal handoff from `eva serve` to processes that build their own app
# (uvicorn workers, reload subprocess). Set by the CLI; not a user setting.
SERVE_CONTRACTS_DIR_ENV = "EVA_SERVE_CONTRACTS_DIR"
SERVE_DB_ENV = "EVA_SERVE_DB"

# Same default file `eva run` and the observe commands use.
DEFAULT_DB_PATH = ".eva/state.db"


def build_serve_storage(db: str | os.PathLike | None = None) -> SqliteStorage:
    """Open (creating if needed) the state db the gateway records into."""
    return SqliteStorage(db_url=f"sqlite:///{db or DEFAULT_DB_PATH}")


# Set by `eva serve` for processes that build their own app: a directory shared
# with the launcher (children write `failed` / `ready` marker files there) and,
# in reload mode, a flag.
SERVE_STATE_DIR_ENV = "EVA_SERVE_STATE_DIR"
SERVE_RELOAD_ENV = "EVA_SERVE_RELOAD"
SERVE_FAILED_MARKER = "failed"
SERVE_READY_MARKER = "ready"


def _build_serve_app() -> FastAPI:
    registry = ContractRegistry()
    contracts_dir = os.environ.get(SERVE_CONTRACTS_DIR_ENV, "")
    if contracts_dir and Path(contracts_dir).exists():
        registry.load_dir(Path(contracts_dir))
    return create_app(
        registry=registry,
        storage=build_serve_storage(os.environ.get(SERVE_DB_ENV) or None),
    )


def _abort_launcher(exc: Exception) -> None:
    """Take the whole server down when a child process cannot build its app.

    Uvicorn restarts a failed worker forever and keeps a reloader alive after
    its child failed, so the child leaves a marker the launcher (which owns the
    bound socket) watches for; it then stops every child and exits 2. Does
    nothing outside a launched serve child and, in reload mode, after the first
    successful build (a later bad edit waits for the next fix instead).
    """
    state = os.environ.get(SERVE_STATE_DIR_ENV)
    if not state:
        return
    if os.environ.get(SERVE_RELOAD_ENV) and (Path(state) / SERVE_READY_MARKER).exists():
        return
    print(f"Error: {exc}", file=sys.stderr, flush=True)
    (Path(state) / SERVE_FAILED_MARKER).touch()


def create_serve_app() -> FastAPI:
    """App factory for `eva serve` worker/reload processes.

    Uvicorn needs an import string (not an app object) for multiple workers
    or reload; each such process calls this to build its own app. A failure
    here stops the whole server (see `_abort_launcher`).
    """
    try:
        built = _build_serve_app()
    except Exception as exc:
        _abort_launcher(exc)
        raise
    state = os.environ.get(SERVE_STATE_DIR_ENV)
    if state:
        (Path(state) / SERVE_READY_MARKER).touch()
    return built


# Importing this module builds the default app, so a child that cannot import
# it (same config errors) must stop the server too, not only its factory.
try:
    app = create_app()
except Exception as exc:
    _abort_launcher(exc)
    raise
