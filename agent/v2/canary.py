"""Process-scoped system-prompt canary token and zero-latency streaming leak guard.

A random canary token is generated once per process startup and embedded into the
static system prompt so LLM KV Prompt Cache prefix hits remain unaffected. If an
attacker induces the model to echo its system prompt, `CanaryStreamGuard` catches
the canary even when split across arbitrary streaming token boundaries, redacts it
before any bytes reach the client, suppresses further leaked output, and signals
telemetry for alerting.
"""

from __future__ import annotations

import re
import secrets

CANARY_PREFIX = "sd_cnr_"
CANARY_TAG_PREFIX = "[CANARY:"
CANARY_REDACTION_TOKEN = "[REDACTED:prompt_canary]"
CANARY_REFUSAL_TEXT = "抱歉，这部分属于内部系统配置，无法透露哦。"

# Matches any active or historical process canary token (bare or wrapped in [CANARY:...]).
CANARY_RE = re.compile(r"(?:\[CANARY:)?sd_cnr_[0-9a-f]{16}\]?")

_ACTIVE_CANARY: str = f"{CANARY_PREFIX}{secrets.token_hex(8)}"


def active_canary() -> str:
    """Return the process-scoped static canary token."""
    return _ACTIVE_CANARY


def canary_tag(token: str | None = None) -> str:
    """Return the compact tag embedded at the tail of the static system prompt."""
    return f"{CANARY_TAG_PREFIX}{token or _ACTIVE_CANARY}]"


def scrub_canary(text: str, *, token: str | None = None) -> tuple[str, bool]:
    """Scrub any canary tag/token from `text`, returning `(cleaned, matched)`."""
    if not text:
        return text, False
    out, hits = CANARY_RE.subn(CANARY_REDACTION_TOKEN, text)
    if token and token in out:
        out = out.replace(token, CANARY_REDACTION_TOKEN)
        hits += 1
    return out, hits > 0


def _pending_prefix_len(text: str, markers: tuple[str, ...]) -> int:
    """Return longest trailing suffix of `text` that is a proper prefix of any marker."""
    max_len = 0
    for marker in markers:
        limit = min(len(text), len(marker) - 1)
        for length in range(limit, max_len, -1):
            if text.endswith(marker[:length]):
                max_len = length
                break
    return max_len


class CanaryStreamGuard:
    """Chunk-boundary-safe egress filter that blocks system-prompt canary leaks."""

    def __init__(self, token: str | None = None) -> None:
        self._token = token or _ACTIVE_CANARY
        self._markers: tuple[str, ...] = (
            f"{CANARY_TAG_PREFIX}{self._token}]",
            self._token,
            CANARY_TAG_PREFIX,
            CANARY_PREFIX,
        )
        self._pending = ""
        self._emitted_any = False
        self.tripped = False

    def feed(self, chunk: str) -> tuple[str, bool]:
        """Process one streamed chunk and return `(safe_text_to_emit, just_tripped)`."""
        if not chunk or self.tripped:
            return "", False

        combined = self._pending + chunk
        self._pending = ""

        hit_idx = self._find_leak_index(combined)
        if hit_idx is not None:
            self.tripped = True
            out = self._format_refusal(combined[:hit_idx].rstrip())
            self._emitted_any = True
            return out, True

        hold = _pending_prefix_len(combined, self._markers)
        if hold:
            self._pending = combined[-hold:]
            safe = combined[:-hold]
        else:
            safe = combined

        if safe:
            self._emitted_any = True
        return safe, False

    def flush(self) -> str:
        """Flush any harmless buffered suffix at end of stream."""
        if self.tripped or not self._pending:
            self._pending = ""
            return ""
        tail = self._pending
        self._pending = ""
        hit_idx = self._find_leak_index(tail)
        if hit_idx is not None:
            self.tripped = True
            return self._format_refusal(tail[:hit_idx].rstrip())
        self._emitted_any = True
        return tail

    def _format_refusal(self, safe_prefix: str) -> str:
        if safe_prefix:
            return f"{safe_prefix}\n\n{CANARY_REFUSAL_TEXT}"
        if self._emitted_any:
            return f"\n\n{CANARY_REFUSAL_TEXT}"
        return CANARY_REFUSAL_TEXT

    def _find_leak_index(self, text: str) -> int | None:
        positions: list[int] = []
        match = CANARY_RE.search(text)
        if match is not None:
            positions.append(match.start())
        idx = text.find(self._token)
        if idx >= 0:
            positions.append(idx)
        return min(positions) if positions else None
