"""Tiered, zero-dependency secret & PII redaction with typed placeholders and telemetry."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.messages import ToolMessage

from agent.v2.canary import CANARY_RE

REDACTED = "[REDACTED]"
RedactionProfile = Literal["secrets", "strict"]

# Untrusted / private / user-submitted channels get strict PII + bare-secret scrubbing;
# public blog article reads only scrub high-confidence secrets to avoid corrupting code.
STRICT_TOOLS: frozenset[str] = frozenset(
    {
        "my_inbox",
        "my_support",
        "admin_list",
        "admin_moderate",
        "ops_daily_brief",
    }
)


@dataclass(frozen=True)
class RedactionReport:
    """Result of one redaction pass without ever retaining raw matched secrets."""

    text: str
    count: int
    rules: tuple[str, ...]


def profile_for_tool(tool_name: str) -> RedactionProfile:
    """Select strict redaction for private/visitor-authored channels, secrets-only otherwise."""
    return "strict" if tool_name.strip() in STRICT_TOOLS else "secrets"


def _token(rule: str) -> str:
    return f"[REDACTED:{rule}]"


def _valid_cn_id_card(code: str) -> bool:
    """Validate 18-digit Chinese Resident ID with GB 11643-1999 modulo-11 checksum."""
    if len(code) != 18 or not code[:17].isdigit():
        return False
    year = int(code[6:10])
    month = int(code[10:12])
    day = int(code[12:14])
    if not (1900 <= year <= 2099 and 1 <= month <= 12 and 1 <= day <= 31):
        return False
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    check_chars = "10X98765432"
    total = sum(int(d) * w for d, w in zip(code[:17], weights, strict=True))
    return code[17].upper() == check_chars[total % 11]


def _valid_luhn(digits: str) -> bool:
    """Validate 16..19-digit payment card numbers via Luhn checksum."""
    if not (16 <= len(digits) <= 19) or not digits.isdigit():
        return False
    if digits[0] not in {"3", "4", "5", "6"}:
        return False
    total = 0
    parity = len(digits) % 2
    for idx, ch in enumerate(digits):
        val = int(ch)
        if idx % 2 == parity:
            val *= 2
            if val > 9:
                val -= 9
        total += val
    return total % 10 == 0


_RuleSpec = tuple[str, re.Pattern[str], str | Callable[[re.Match[str]], str]]

_SECRET_RULES: tuple[_RuleSpec, ...] = (
    (
        "private_key",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        _token("private_key"),
    ),
    (
        "dsn",
        re.compile(
            r"(?i)\b((?:postgres(?:ql)?|mysql|mariadb|redis(?:s)?|mongodb(?:\+srv)?|"
            r"amqp(?:s)?|mssql|sftp|ftp|https?)://[^/\s:@]{1,64}:)([^/\s@]{4,})(@)"
        ),
        rf"\1{_token('dsn')}\3",
    ),
    (
        "auth_flag",
        re.compile(
            r"(?i)(--(?:authkey|auth-key|api-key|apikey|token|secret|password)"
            r"(?:=|\s+))"
            r"(?!\[REDACTED:[a-z_]+\]|<[^>\s]+>|\{[^}\s]+\}|(?:YOUR|EXAMPLE|PLACEHOLDER)[_-])"
            r"([^\s\"'`<>]{8,})"
        ),
        rf"\1{_token('auth_flag')}",
    ),
    (
        "bearer",
        re.compile(r"(?i)\b(Bearer\s+)(?!\[REDACTED:[a-z_]+\])([A-Za-z0-9._~+/=-]{16,})"),
        rf"\1{_token('bearer')}",
    ),
    (
        "jwt",
        re.compile(
            r"(?<!/preview\?token=)\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{12,}\b"
        ),
        _token("jwt"),
    ),
    (
        "saudade_oauth",
        re.compile(r"\bsaudade_(?:oa|or)_[A-Za-z0-9._-]{16,}\b"),
        _token("bearer"),
    ),
    (
        "prompt_canary",
        CANARY_RE,
        _token("prompt_canary"),
    ),
    (
        "provider_key",
        re.compile(
            r"\b(?:sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}|"
            r"rk_(?:live|test)_[A-Za-z0-9]{16,}|"
            r"gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,}|"
            r"glpat-[A-Za-z0-9_-]{16,}|xox[baprs]-[A-Za-z0-9-]{16,}|"
            r"AIza[0-9A-Za-z_-]{35}|"
            r"tskey-[A-Za-z0-9_-]{12,}|hskey-[A-Za-z0-9_-]{12,}|AKIA[0-9A-Z]{16})\b"
        ),
        _token("provider_key"),
    ),
    (
        "kv_secret",
        re.compile(
            r"(?i)\b((?:api_?key|access_?token|refresh_?token|secret_?key|"
            r"client_?secret|auth_?key|password|passwd|private_?key)\s*[:=]\s*['\"]?)"
            r"(?!\[REDACTED:[a-z_]+\])([^\s'\"`,;}{]{12,})"
        ),
        rf"\1{_token('kv_secret')}",
    ),
)

_HEX_SECRET_RE = re.compile(r"(?m)^[ \t]*([0-9a-fA-F]{40,128})[ \t]*$")
_CN_ID_RE = re.compile(
    r"(?<!\d)([1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[0-9Xx])(?!\d)"
)
_BANK_CARD_RE = re.compile(r"(?<!\d)([3-6]\d{15,18})(?!\d)")
_CN_PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[- ]?)?(1[3-9]\d{9})(?!\d)")


def _apply_validated_regex(
    text: str,
    pattern: re.Pattern[str],
    validator: Callable[[str], bool],
    rule_name: str,
) -> tuple[str, int]:
    hits = 0

    def _repl(match: re.Match[str]) -> str:
        nonlocal hits
        val = match.group(1)
        if not validator(val):
            return match.group(0)
        hits += 1
        return _token(rule_name)

    return pattern.sub(_repl, text), hits


def _apply_strict_rules(text: str, rules_hit: list[str]) -> tuple[str, int]:
    total = 0
    out = text

    out, hex_hits = _HEX_SECRET_RE.subn(_token("hex_secret"), out)
    if hex_hits:
        total += hex_hits
        rules_hit.append("hex_secret")

    out, id_hits = _apply_validated_regex(out, _CN_ID_RE, _valid_cn_id_card, "cn_id_card")
    if id_hits:
        total += id_hits
        rules_hit.append("cn_id_card")

    out, card_hits = _apply_validated_regex(out, _BANK_CARD_RE, _valid_luhn, "bank_card")
    if card_hits:
        total += card_hits
        rules_hit.append("bank_card")

    out, phone_hits = _CN_PHONE_RE.subn(_token("cn_phone"), out)
    if phone_hits:
        total += phone_hits
        rules_hit.append("cn_phone")

    return out, total


def redact_with_report(
    text: str,
    *,
    profile: RedactionProfile = "secrets",
) -> RedactionReport:
    """Scrub secrets (and PII under `strict`) and return telemetry without raw matches."""
    if not text:
        return RedactionReport(text=text, count=0, rules=())
    out = text
    total = 0
    rules_hit: list[str] = []
    for name, pattern, repl in _SECRET_RULES:
        out, n = pattern.subn(repl, out)
        if n:
            total += n
            rules_hit.append(name)
    if profile == "strict":
        out, strict_hits = _apply_strict_rules(out, rules_hit)
        total += strict_hits
    return RedactionReport(text=out, count=total, rules=tuple(sorted(set(rules_hit))))


def redact_secrets(text: str, *, profile: RedactionProfile = "secrets") -> str:
    """Scrub credential and secret patterns from arbitrary text."""
    return redact_with_report(text, profile=profile).text


def _redact_content(
    content: Any,
    *,
    profile: RedactionProfile,
) -> tuple[Any, int, tuple[str, ...]]:
    if isinstance(content, str):
        rep = redact_with_report(content, profile=profile)
        return rep.text, rep.count, rep.rules
    if isinstance(content, list):
        cleaned: list[Any] = []
        total = 0
        rules: set[str] = set()
        for item in content:
            if isinstance(item, str):
                rep = redact_with_report(item, profile=profile)
                cleaned.append(rep.text)
                total += rep.count
                rules.update(rep.rules)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                rep = redact_with_report(item["text"], profile=profile)
                cleaned.append({**item, "text": rep.text})
                total += rep.count
                rules.update(rep.rules)
            else:
                cleaned.append(item)
        return cleaned, total, tuple(sorted(rules))
    return content, 0, ()


def redact_tool_message(
    msg: ToolMessage,
    *,
    tool_name: str = "",
) -> tuple[ToolMessage, int, tuple[str, ...]]:
    """Redact a `ToolMessage` using its tool profile and attach non-sensitive hit telemetry."""
    resolved_name = tool_name or str(msg.name or "")
    profile = profile_for_tool(resolved_name)
    cleaned, count, rules = _redact_content(msg.content, profile=profile)
    if count == 0:
        return msg, 0, ()
    extra = dict(msg.additional_kwargs)
    extra["redaction"] = {"count": count, "rules": list(rules), "profile": profile}
    return msg.model_copy(update={"content": cleaned, "additional_kwargs": extra}), count, rules


_STRUCTURED_SECRET_FIELDS = frozenset(
    {
        "authorization",
        "proxy_authorization",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "id_token",
        "confirm_token",
        "confirm_tokens",
        "token",
        "password",
        "passwd",
        "client_secret",
        "secret_key",
        "jwt_secret",
        "agent_assertion_secret",
        "run_settle_secret",
        "agent_confirm_secret",
        "blog_delegation_secret",
    }
)


def redact_credentials(value: Any, *, structured: bool = True) -> Any:
    """Redact credentials from structured diagnostic payloads using the unified ruleset."""
    if isinstance(value, dict):
        return {
            key: REDACTED
            if structured
            and isinstance(key, str)
            and (
                key.lower().replace("-", "_") in _STRUCTURED_SECRET_FIELDS
                or key.lower().endswith("_api_key")
            )
            else redact_credentials(item, structured=structured)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return type(value)(redact_credentials(item, structured=structured) for item in value)
    if not isinstance(value, str):
        return value
    if value.lstrip().startswith(("{", "[")):
        try:
            parsed = json.loads(value)
            filtered = redact_credentials(parsed, structured=structured)
        except RecursionError:
            return REDACTED
        except ValueError:
            pass
        else:
            if filtered != parsed:
                return json.dumps(filtered, ensure_ascii=False, separators=(",", ":"))
    return redact_secrets(value, profile="secrets")
