# core/costing.py
"""Estimate USD cost from LLM token usage.

No imports from core/models.py or core/storage.py — self-contained.

Pricing: (prompt_cost_per_1k_tokens, completion_cost_per_1k_tokens) in USD.
Source: provider pricing pages as of 2025-Q1; update as rates change.
"""

from __future__ import annotations

# {provider: {model: (prompt_$/1k, completion_$/1k)}}
# provider keys match LLMCompletion.provider / litellm custom_llm_provider
# model keys match LLMCompletion.model (as returned by litellm)
PRICING_TABLE: dict[str, dict[str, tuple[float, float]]] = {
    "openai": {
        "gpt-4o":           (0.0025, 0.0100),
        "gpt-4o-mini":      (0.00015, 0.0006),  # $0.150/$0.600 per 1M → /1k
        "gpt-4-turbo":      (0.0100, 0.0300),
        "gpt-3.5-turbo":    (0.0005, 0.0015),
    },
    "anthropic": {
        "claude-3-5-sonnet-20241022": (0.0030, 0.0150),
        "claude-3-5-sonnet":          (0.0030, 0.0150),  # alias w/o date suffix
        "claude-3-5-haiku-20241022":  (0.0008, 0.0040),
        "claude-3-5-haiku":           (0.0008, 0.0040),
        "claude-3-opus-20240229":     (0.0150, 0.0750),
        "claude-3-opus":              (0.0150, 0.0750),
    },
    "google": {
        "gemini-1.5-pro":   (0.0035, 0.0105),
        "gemini-1.5-flash":  (0.00035, 0.00105),
    },
}


def resolve_pricing(
    provider: str | None, model: str | None
) -> tuple[str, str] | None:
    """Decide the (provider, model) PRICING_TABLE keys for a call, or None.

    The one place that maps what a writer knows about a call to table keys.

    Rules, in order:
      1. A model id of the form ``<provider>/<model>`` whose prefix is a
         table provider names both; the prefix wins over ``provider``.
      2. A known ``provider`` (case-insensitive) prices the model under that
         provider only; the model is never priced under another provider.
      3. No ``provider`` (a gateway reply carries only a model id): the model
         is priced under the single table provider that lists it.
      4. Anything else (unknown provider, unknown model, a model listed by
         several providers) is unpriced.

    Matching is exact and case-insensitive; no date-suffix or prefix guessing.
    """
    model_key = (model or "").strip().lower()
    provider_key = (provider or "").strip().lower()
    if not model_key:
        return None
    head, sep, tail = model_key.partition("/")
    if sep and head in PRICING_TABLE:
        provider_key, model_key = head, tail
    if provider_key:
        if model_key in PRICING_TABLE.get(provider_key, {}):
            return provider_key, model_key
        return None
    owners = [p for p, models in PRICING_TABLE.items() if model_key in models]
    return (owners[0], model_key) if len(owners) == 1 else None


def provider_of(provider: str | None, model: str | None) -> str | None:
    """Provider name to store on a usage row.

    The resolved table provider when the call is priceable; else the given
    ``provider``, else the ``<prefix>`` of a ``<prefix>/<model>`` id, else None.
    """
    resolved = resolve_pricing(provider, model)
    if resolved:
        return resolved[0]
    if provider:
        return provider
    head, sep, _ = (model or "").partition("/")
    return head if sep and head else None


def estimate_cost(
    provider: str | None,
    model: str | None,
    prompt_tokens: int | None,
    completion_tokens: int | None,
) -> float | None:
    """Return estimated USD cost for a completion, or None when unknown.

    Args:
        provider: LLM provider (e.g. "openai") or None/"" when only a model id
                  is known. See ``resolve_pricing`` for the matching rules.
        model:    Model id, plain (``gpt-4o``) or ``provider/model``.
        prompt_tokens:     Prompt/input tokens, or None if not reported.
        completion_tokens: Completion/output tokens, or None if not reported.

    Returns:
        Estimated cost in USD, or None when the provider/model is not in the
        table or the call reported no token counts (never 0 for "unknown").
    """
    if prompt_tokens is None and completion_tokens is None:
        return None
    resolved = resolve_pricing(provider, model)
    if resolved is None:
        return None
    prompt_cost, completion_cost = PRICING_TABLE[resolved[0]][resolved[1]]
    return ((prompt_tokens or 0) / 1_000.0) * prompt_cost + (
        (completion_tokens or 0) / 1_000.0
    ) * completion_cost


def usage_from_body(body: object) -> tuple[str | None, dict] | None:
    """Pull ``(model, usage)`` from a parsed reply body, or None if it has none.

    A reply reports usage when it is a JSON object with a ``usage`` object
    carrying at least one integer token count.
    """
    if not isinstance(body, dict) or not isinstance(body.get("usage"), dict):
        return None
    usage = body["usage"]
    if not any(
        isinstance(usage.get(k), int) and not isinstance(usage.get(k), bool)
        for k in ("prompt_tokens", "completion_tokens", "total_tokens")
    ):
        return None
    model = body.get("model")
    return (model if isinstance(model, str) and model else None), usage


def usage_from_reply(text: str) -> tuple[str | None, dict] | None:
    """``usage_from_body`` for raw reply text (None when it is not JSON)."""
    import json

    try:
        return usage_from_body(json.loads(text))
    except (TypeError, ValueError):
        return None
