# core/redaction.py — Content redaction and truncation helpers.
# Self-contained: no imports from other core modules to avoid circular deps.
from __future__ import annotations

import re
from dataclasses import dataclass

_REDACTED = "[REDACTED]"


def redact_artifact(content: str, policy: list[str]) -> str:
    """Replace all regex matches from *policy* with ``[REDACTED]``.

    Args:
        content: Raw artifact text to sanitise.
        policy: List of regex pattern strings. Each is compiled with
                ``re.DOTALL`` so ``.`` matches newlines too.

    Returns:
        Sanitised copy of *content*; original is never mutated.
    """
    for pattern in policy:
        content = re.sub(pattern, _REDACTED, content, flags=re.DOTALL)
    return content


def should_truncate(size_bytes: int, max_bytes: int) -> bool:
    """Return True when *size_bytes* exceeds *max_bytes*.

    Args:
        size_bytes: Actual payload size.
        max_bytes:  Configured ceiling (0 means never truncate).
    """
    if max_bytes <= 0:
        return False
    return size_bytes > max_bytes


@dataclass(frozen=True)
class Sanitized:
    """Content as it will be stored, plus what was done to it."""

    text: str
    # UTF-8 size after redaction, before truncation.
    size_bytes: int
    redacted: bool
    truncated: bool

    @property
    def changed(self) -> bool:
        return self.redacted or self.truncated


def sanitize_content(content: str, patterns: list[str], max_bytes: int) -> Sanitized:
    """Redact, then truncate to at most *max_bytes* UTF-8 bytes.

    Redaction runs on the whole content first, so a match that straddles the
    cut is replaced before the cut is made. A cut that would split a
    multi-byte character drops the partial character.
    """
    text = redact_artifact(content, patterns) if patterns else content
    redacted = text != content
    data = text.encode()
    truncated = should_truncate(len(data), max_bytes)
    if truncated:
        text = data[:max_bytes].decode("utf-8", errors="ignore")
    return Sanitized(text, len(data), redacted, truncated)
