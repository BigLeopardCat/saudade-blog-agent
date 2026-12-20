"""Generic defense-in-depth secret redaction for tool outputs (RFC Section 1.3)."""

from __future__ import annotations

import re
from typing import Any

from langchain_core.messages import ToolMessage

REDACTED = "[REDACTED]"

# Patterns ordered from broadest multi-line blocks to inline tokens/flags.
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        REDACTED,
    ),
    (
        re.compile(
            r"(?i)(--(?:authkey|auth-key|api-key|apikey|token|secret|password)(?:=|\s+))([^\s\"'`]{8,})"
        ),
        rf"\1{REDACTED}",
    ),
    (
        re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._~+/=-]{16,})"),
        rf"\1{REDACTED}",
    ),
    (
        re.compile(
            r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|"
            r"tskey-[A-Za-z0-9_-]{12,}|hskey-[A-Za-z0-9_-]{12,}|AKIA[0-9A-Z]{16})\b"
        ),
        REDACTED,
    ),
    (
        re.compile(
            r"(?i)\b((?:api_?key|access_?token|refresh_?token|secret_?key|"
            r"client_?secret|auth_?key|password)\s*[:=]\s*['\"]?)([^\s'\"`,;}{]{12,})"
        ),
        rf"\1{REDACTED}",
    ),
)


def redact_secrets(text: str) -> str:
    """Scrub common credential and secret patterns from arbitrary text."""
    if not text:
        return text
    out = text
    for pattern, repl in _PATTERNS:
        out = pattern.sub(repl, out)
    return out


def _redact_content(content: Any) -> Any:
    if isinstance(content, str):
        return redact_secrets(content)
    if isinstance(content, list):
        cleaned: list[Any] = []
        for item in content:
            if isinstance(item, str):
                cleaned.append(redact_secrets(item))
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                cleaned.append({**item, "text": redact_secrets(item["text"])})
            else:
                cleaned.append(item)
        return cleaned
    return content


def redact_tool_message(msg: ToolMessage) -> ToolMessage:
    """Return a copy of `msg` with secret-like substrings redacted if changed."""
    cleaned = _redact_content(msg.content)
    if cleaned == msg.content:
        return msg
    return msg.model_copy(update={"content": cleaned})
