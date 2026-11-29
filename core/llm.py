# core/llm.py
from collections.abc import Mapping
from contextvars import ContextVar
import os
from typing import Any

from pydantic import BaseModel


class LLMCompletion(BaseModel):
    """Structured result from LiteLLMAdapter.complete()."""

    content: str
    provider: str | None
    model: str
    usage: dict
    raw_response: dict | None


_USAGE_LOG: ContextVar[list[Any] | None] = ContextVar("eva_llm_usage_log", default=None)


def record_completion(completion: Any) -> None:
    """Append a completion to the active task-local usage log, if any."""
    log = _USAGE_LOG.get()
    if log is not None:
        log.append(completion)


def _extract_usage(usage_obj: Any) -> dict:
    """Coerce a LiteLLM usage object into a plain dict.

    Handles three shapes a provider may return:

      1. Mapping / dict — used directly.
      2. Pydantic model or dataclass-style object — pulled via .model_dump()
         (or vars()/__dict__ as a fallback).
      3. Plain attribute object — manual extraction of prompt_tokens,
         completion_tokens, total_tokens.

    Returns {} for None or anything that yields nothing usable. Never raises
    on malformed inputs — callers depend on this to keep token capture from
    crashing the whole call.
    """
    if usage_obj is None:
        return {}

    # 1. Mapping protocol — covers dict and dict-like objects.
    if isinstance(usage_obj, Mapping):
        try:
            return dict(usage_obj)
        except Exception:
            pass

    # 2. Pydantic-style .model_dump() (preferred — emits canonical keys).
    model_dump = getattr(usage_obj, "model_dump", None)
    if callable(model_dump):
        try:
            dumped = model_dump()
            if isinstance(dumped, Mapping):
                return dict(dumped)
        except Exception:
            pass

    # 3. __dict__ fallback — covers vanilla dataclass / SimpleNamespace.
    obj_dict = getattr(usage_obj, "__dict__", None)
    if isinstance(obj_dict, dict) and obj_dict:
        return {k: v for k, v in obj_dict.items() if not k.startswith("_")}

    # 4. Plain attribute access — last resort.
    fields = ("prompt_tokens", "completion_tokens", "total_tokens")
    extracted = {f: getattr(usage_obj, f, None) for f in fields}
    if any(v is not None for v in extracted.values()):
        return {k: v for k, v in extracted.items() if v is not None}

    return {}


class LiteLLMAdapter:
    """Async LLM adapter backed by LiteLLM.

    Requires the optional 'llm' extra: uv add --optional llm litellm
    """

    def __init__(self, model: str = "gpt-4o-mini", **kwargs: Any):
        self.model = model
        self.kwargs = kwargs

    async def complete(
        self, messages: list[dict[str, Any]], **kwargs: Any
    ) -> LLMCompletion:
        import litellm  # deferred — only required when adapter is used

        response = await litellm.acompletion(
            model=self.model,
            messages=messages,
            **{**self.kwargs, **kwargs},
        )
        content = response.choices[0].message.content

        usage_obj = getattr(response, "usage", None)
        usage: dict = _extract_usage(usage_obj)

        raw_response: dict | None = None
        try:
            raw_response = response.model_dump()
        except Exception:
            pass

        completion = LLMCompletion(
            content=content,
            provider=(getattr(response, "_hidden_params", None) or {}).get(
                "custom_llm_provider"
            ),
            model=getattr(response, "model", None) or self.model,
            usage=usage,
            raw_response=raw_response,
        )
        record_completion(completion)
        return completion


def build_vision_message(text: str, image_url: str) -> dict:
    """Build an OpenAI-style vision message with text and image_url content parts."""
    return {
        "role": "user",
        "content": [
            {"type": "text", "text": text},
            {"type": "image_url", "image_url": {"url": image_url}},
        ],
    }


class JudgeConfigError(ValueError):
    """The judge is configured but cannot be built (e.g. key env var unset)."""


def build_llm_adapter(config: Any | None = None) -> "LiteLLMAdapter | None":
    """Construct the judge adapter from env / eva.yaml, or None when unconfigured.

    Resolution order: ``EVA_JUDGE_MODEL`` env var, then ``judge.model`` from
    EvaConfig. Returns None cleanly when neither is set — callers treat that
    as "judge evaluators unavailable" and skip them with a reason instead of
    failing the run.

    Endpoint settings map onto LiteLLM kwargs: ``EVA_JUDGE_BASE_URL`` /
    ``judge.base_url`` -> ``api_base``; the env var named by
    ``judge.api_key_env`` -> ``api_key``; ``judge.timeout_s`` -> ``timeout``.
    Raises JudgeConfigError when ``api_key_env`` names an unset variable.
    """
    judge = getattr(config, "judge", None)
    model = os.environ.get("EVA_JUDGE_MODEL") or getattr(judge, "model", None)
    if not model:
        return None
    kwargs = dict(getattr(judge, "params", None) or {})
    base_url = os.environ.get("EVA_JUDGE_BASE_URL") or getattr(judge, "base_url", None)
    if base_url:
        kwargs["api_base"] = base_url
    key_env = getattr(judge, "api_key_env", None)
    if base_url and not key_env:
        # Custom endpoint without a named key: never fall back to the ambient
        # OPENAI_API_KEY (would leak to a third-party host); send a placeholder
        # so keyless local servers still work.
        kwargs.setdefault("api_key", "none")
    if key_env:
        key = os.environ.get(key_env)
        if not key:
            raise JudgeConfigError(
                f"judge.api_key_env {key_env!r} is not set in the environment"
            )
        kwargs["api_key"] = key
    timeout_s = getattr(judge, "timeout_s", None)
    if timeout_s is not None:
        kwargs["timeout"] = timeout_s
    return LiteLLMAdapter(model=model, **kwargs)
