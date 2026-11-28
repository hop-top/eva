# core/config.py
"""EvaConfig — project-level configuration loaded from eva.yaml."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator


class ObservabilityConfig(BaseModel):
    """Observability sub-config nested under ``observability:`` in eva.yaml."""

    sample_rate: float = Field(
        default=1.0,
        ge=0.0,
        le=1.0,
        description="Fraction of requests for which full artifact writes occur (0.0-1.0).",
    )
    redaction_patterns: list[str] = Field(
        default_factory=list,
        description="Regex patterns; matches in artifact content are replaced with [REDACTED].",
    )
    artifact_max_size_bytes: int = Field(
        default=0,
        ge=0,
        description="Max stored artifact content in bytes; longer content is truncated. 0 = unlimited.",
    )
    retention_ttl_days: int = Field(
        default=0,
        ge=0,
        description="Default age in days for `eva store prune`. Nothing is deleted without that command. 0 = none configured.",
    )

    @field_validator("redaction_patterns")
    @classmethod
    def _patterns_compile(cls, patterns: list[str]) -> list[str]:
        for pattern in patterns:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"invalid regex {pattern!r}: {exc}") from exc
        return patterns


class JudgeConfig(BaseModel):
    """LLM-judge sub-config nested under ``judge:`` in eva.yaml.

    ``EVA_JUDGE_MODEL`` / ``EVA_JUDGE_BASE_URL`` env vars override ``model`` /
    ``base_url``. No model configured in either place means judge-based
    evaluators are skipped with a reason.
    """

    model: str | None = Field(
        default=None,
        description="LiteLLM model id for judge evaluators (e.g. 'gpt-4o-mini').",
    )
    base_url: str | None = Field(
        default=None,
        description="OpenAI-compatible endpoint for the judge (self-hosted, proxy).",
    )
    api_key_env: str | None = Field(
        default=None,
        description="NAME of the env var holding the judge API key (never the key).",
    )
    timeout_s: float | None = Field(
        default=None,
        gt=0,
        description="Per-request timeout in seconds for judge calls.",
    )
    params: dict[str, Any] = Field(
        default_factory=dict,
        description="Extra kwargs passed through to the LiteLLM adapter.",
    )


class EvaConfig(BaseModel):
    version: str = "1"
    project: str = "eva"
    storage: str = "sqlite"
    otel: str = "noop"
    concurrency: str = "semaphore"
    max_workers: int = 4
    min_score: float = 0.0
    observability: ObservabilityConfig = Field(default_factory=ObservabilityConfig)
    judge: JudgeConfig = Field(default_factory=JudgeConfig)


_CONFIG_FILENAME = "eva.yaml"

_CONFIG_TEMPLATE = """\
# eva.yaml — project configuration
# version: "1"
# project: eva
# storage: sqlite        # sqlite | postgres | custom plugin
# otel: noop             # noop | stdout | otlp
# concurrency: semaphore # semaphore | thread
# max_workers: 4
# min_score: 0.0
# judge:
#   model: gpt-4o-mini           # LiteLLM model for judge evaluators (env EVA_JUDGE_MODEL overrides)
#   base_url: http://localhost:11434/v1  # OpenAI-compatible endpoint (env EVA_JUDGE_BASE_URL overrides)
#   api_key_env: MY_JUDGE_KEY    # NAME of the env var holding the key, not the key
#   timeout_s: 60                # per-request timeout, seconds
#   params: {}                   # extra LiteLLM kwargs
# observability:
#   sample_rate: 1.0             # 0.0-1.0; fraction of requests with artifact writes
#   redaction_patterns: []       # regex list; matches replaced with [REDACTED]
#   artifact_max_size_bytes: 0   # stored content above this is truncated; 0 = unlimited
#   retention_ttl_days: 0        # default age for `eva store prune`; 0 = none
"""


def find_and_load_config(start: Path | None = None) -> EvaConfig:
    """Walk up from *start* (default: cwd) looking for eva.yaml.

    Returns default EvaConfig if none found.
    """
    current = (start or Path.cwd()).resolve()
    for candidate in [current, *current.parents]:
        config_file = candidate / _CONFIG_FILENAME
        if config_file.exists():
            raw: dict[str, Any] = yaml.safe_load(config_file.read_text()) or {}
            return EvaConfig.model_validate(raw)
    return EvaConfig()
