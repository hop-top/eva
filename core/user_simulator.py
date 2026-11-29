# core/user_simulator.py
from __future__ import annotations

import json
import uuid
from typing import Any

from core.costing import estimate_cost, provider_of
from core.llm import _extract_usage
from core.models import UsageRecord

DEFAULT_PERSONA = "helpful user"


def _opt_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _completion_to_usage_record(
    completion: Any, invocation_id: str = ""
) -> UsageRecord | None:
    usage = _extract_usage(getattr(completion, "usage", None))
    if not usage:
        return None
    raw_model = getattr(completion, "model", None)
    model = raw_model if isinstance(raw_model, str) and raw_model else "unknown"
    raw_provider = getattr(completion, "provider", None)
    provider = (
        raw_provider
        if isinstance(raw_provider, str) and raw_provider
        else provider_of(None, model)
    )
    prompt_tokens = _opt_int(usage.get("prompt_tokens"))
    completion_tokens = _opt_int(usage.get("completion_tokens"))
    total_tokens = _opt_int(usage.get("total_tokens"))
    if total_tokens is None and (
        prompt_tokens is not None or completion_tokens is not None
    ):
        total_tokens = (prompt_tokens or 0) + (completion_tokens or 0)

    cost = estimate_cost(
        provider=provider,
        model=model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )
    return UsageRecord(
        usage_id=str(uuid.uuid4()),
        invocation_id=invocation_id,
        scope="user_simulator",
        provider=provider,
        model=model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        estimated_cost_usd=cost,
        raw_usage_json=json.dumps(usage),
    )


class UserSimulator:
    """Goal-driven simulated user that produces the next user turn until DONE."""

    def __init__(self, llm_adapter: Any) -> None:
        self.llm = llm_adapter

    async def next_turn(
        self,
        persona: str,
        goal: str,
        history: list[dict[str, str]],
        *,
        invocation_id: str = "",
    ) -> tuple[str | None, UsageRecord | None]:
        effective_persona = persona or DEFAULT_PERSONA
        history_text = (
            "\n".join(f"{t['role']}: {t['content']}" for t in history)
            if history
            else "(start of conversation)"
        )
        prompt = (
            f"You are role-playing a user with the following persona: {effective_persona}.\n"
            f"Your goal in this conversation: {goal}\n\n"
            f"Conversation so far:\n{history_text}\n\n"
            "Instructions:\n"
            "- Reply with one concise, natural user message to continue toward your goal.\n"
            "- Do not include a role prefix or commentary.\n"
            "- If your goal has been completely satisfied or the assistant has clearly finished, "
            "reply with exact DONE."
        )
        completion = await self.llm.complete([{"role": "user", "content": prompt}])
        usage_record = _completion_to_usage_record(
            completion, invocation_id=invocation_id
        )
        text = (getattr(completion, "content", None) or "").strip()
        if not text or text.upper() == "DONE":
            return None, usage_record
        return text, usage_record
