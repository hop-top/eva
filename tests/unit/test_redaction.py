# tests/unit/test_redaction.py
"""core.redaction: pattern redaction and truncation."""
from __future__ import annotations

import pytest
from core.redaction import redact_artifact, sanitize_content


# ---------------------------------------------------------------------------
# redact_artifact
# ---------------------------------------------------------------------------


def test_redact_artifact_scrubs_matches_and_keeps_the_rest():
    content = '{"api_key": "sk-supersecret123", "query": "hello"}'
    result = redact_artifact(content, [r'"api_key"\s*:\s*"[^"]+"'])
    assert result == '{[REDACTED], "query": "hello"}'


def test_redact_artifact_multiple_patterns():
    content = "token: Bearer abc123\nemail: user@example.com"
    patterns = [
        r"Bearer\s+\S+",
        r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
    ]
    result = redact_artifact(content, patterns)
    assert result == "token: [REDACTED]\nemail: [REDACTED]"


def test_redact_artifact_replaces_every_match_of_a_pattern():
    assert redact_artifact("k=1 k=2 k=3", [r"k=\d"]) == "[REDACTED] [REDACTED] [REDACTED]"


def test_redact_artifact_dot_matches_newlines():
    assert redact_artifact("a\nSECRET\nb", [r"SECRET.b"]) == "a\n[REDACTED]"


@pytest.mark.parametrize(
    "content,patterns",
    [
        ('{"api_key": "sk-secret"}', []),
        ('{"q": "hello"}', [r'"api_key"\s*:\s*"[^"]+"']),
    ],
)
def test_redact_artifact_unchanged_without_match(content, patterns):
    assert redact_artifact(content, patterns) == content


# ---------------------------------------------------------------------------
# sanitize_content
# ---------------------------------------------------------------------------


def test_sanitize_redacts_before_truncating():
    res = sanitize_content("echo sk-LIVEKEY123456 done", [r"sk-\w+"], 12)
    assert res.text == "echo [REDACT"
    assert res.size_bytes == len("echo [REDACTED] done")
    assert res.redacted and res.truncated


def test_sanitize_cut_never_splits_a_character():
    res = sanitize_content("aé", [], 2)  # é is 2 bytes; only "a" fits whole
    assert res.text == "a" and res.truncated and res.size_bytes == 3


def test_sanitize_no_policy_is_identity():
    res = sanitize_content("abc", [], 0)
    assert (res.text, res.size_bytes, res.changed) == ("abc", 3, False)


def test_sanitize_content_at_the_cap_is_not_truncated():
    assert not sanitize_content("abcd", [], 4).truncated
    assert sanitize_content("abcde", [], 4).truncated
