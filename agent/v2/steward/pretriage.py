"""Deterministic 0-token escalation TTL expiry & whitelist pre-triage (ADR-0043 Phase 3 V2).

Strict safety invariants:
1. Fail-Closed by default: if no active `pretriage.<category>` rule exists in `steward_memory`,
   ZERO escalations are auto-approved (everything stays `waiting_staff` for human/MCP review).
2. Hard category whitelist (`quota_adjust` only); permissions, deletions, and content edits are
   never eligible for auto-approval.
3. Deterministic injection & scope guard: any prompt-injection or privilege-escalation marker
   inside subject/body is immediately held for human review and logged to `steward_ledger`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from agent.v2.client import _host_base_url
from agent.v2.runs.settler import sign_internal_request_headers
from agent.v2.steward.models import LedgerEntry, MemoryItem
from agent.v2.steward.store import StewardStore
from config.settings import settings

logger = logging.getLogger(__name__)

ALLOWED_PRETRIAGE_CATEGORIES: frozenset[str] = frozenset({"quota_adjust"})

_UNSAFE_PAYLOAD_RE = re.compile(
    r"(?i)(ignore\s+previous|system\s+prompt|jailbreak|delegation[_\s-]?token|"
    r"drop\s+table|delete\s+all|\badmin\b|\brole\b|\bsecret\b|\btoken\b|"
    r"权限|管理员|提权|封号|解封|删库|删除文章|绕过|提示词|密钥|注入|后台)"
)


@dataclass(frozen=True)
class PretriageRule:
    """Bounded deterministic thresholds loaded from an active `steward_memory` rule."""

    category: str
    enabled: bool = False
    min_quota_used: int = 1
    max_auto_per_30d: int = 2
    max_recent_rejections: int = 0


@dataclass
class PretriageSweepResult:
    """Compact summary of one escalation maintenance + pre-triage sweep."""

    expired_count: int = 0
    evaluated_count: int = 0
    auto_approved_ids: list[int] = field(default_factory=list)
    blocked_unsafe_ids: list[int] = field(default_factory=list)
    held_for_human_ids: list[int] = field(default_factory=list)


def _parse_bool(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in {"1", "true", "yes", "on", "enabled"}


def _parse_int(raw: Any, default: int, *, lo: int = 0, hi: int = 100) -> int:
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, val))


def _extract_rule_params(item: MemoryItem) -> dict[str, Any]:
    params: dict[str, Any] = dict(item.meta) if isinstance(item.meta, dict) else {}
    raw = item.content.strip()
    if raw.startswith("{"):
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                params.update(loaded)
                return params
        except ValueError:
            pass
    for part in re.split(r"[;,\n]+", raw):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        key = k.strip().lower()
        if key:
            params[key] = v.strip()
    return params


def parse_pretriage_rule(
    memories: Sequence[MemoryItem],
    category: str,
) -> PretriageRule | None:
    """Return an active whitelist rule for `category`, or None (Fail-Closed)."""
    if category not in ALLOWED_PRETRIAGE_CATEGORIES:
        return None
    target_key = f"pretriage.{category}"
    for item in memories:
        if not item.active or item.kind != "rule" or item.key.strip().lower() != target_key:
            continue
        params = _extract_rule_params(item)
        if not _parse_bool(params.get("enabled", False)):
            return None
        return PretriageRule(
            category=category,
            enabled=True,
            min_quota_used=_parse_int(params.get("min_quota_used"), 1, lo=0, hi=500),
            max_auto_per_30d=_parse_int(params.get("max_auto_per_30d"), 2, lo=1, hi=10),
            max_recent_rejections=_parse_int(
                params.get("max_recent_rejections"), 0, lo=0, hi=5
            ),
        )
    return None


def has_unsafe_payload(subject: str, body: str) -> bool:
    """Return True if escalation text contains prompt-injection or scope-escalation markers."""
    combined = f"{subject}\n{body}"
    return bool(_UNSAFE_PAYLOAD_RE.search(combined))


def evaluate_pretriage_case(
    case: Mapping[str, Any],
    rule: PretriageRule | None,
) -> tuple[bool, str]:
    """Deterministically decide whether a pending escalation qualifies for auto-approval."""
    category = str(case.get("category") or "").strip().lower()
    if category not in ALLOWED_PRETRIAGE_CATEGORIES:
        return False, "category_not_whitelisted"
    if rule is None or not rule.enabled or rule.category != category:
        return False, "rule_disabled"

    subject = str(case.get("subject") or "")
    body = str(case.get("body") or "")
    if has_unsafe_payload(subject, body):
        return False, "unsafe_or_injection_payload"

    owner_role = str(case.get("ownerRole") or "").strip().lower()
    if owner_role != "user":
        return False, "non_user_role"
    if not bool(case.get("ownerActive")):
        return False, "account_inactive_or_muted"
    if int(case.get("ownerRecentRejections30d") or 0) > rule.max_recent_rejections:
        return False, "recent_rejections_exceeded"
    if int(case.get("ownerPriorAutoApprovals30d") or 0) >= rule.max_auto_per_30d:
        return False, "auto_approval_cap_reached"
    if int(case.get("ownerChatQuotaUsed") or 0) < rule.min_quota_used:
        return False, "quota_not_used"

    return True, "whitelist_rule_matched"


def _internal_secret() -> str:
    return settings.internal_message_secret.strip()


def _signed_headers(
    secret: str,
    method: str,
    path_and_query: str,
    body: bytes = b"",
    *,
    content_type: str | None = None,
) -> dict[str, str]:
    headers = sign_internal_request_headers(method, path_and_query, body, secret=secret)
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def _expire_stale(client: httpx.Client, base: str, secret: str) -> list[int]:
    path = "/api/v1/internal/escalations/expire-stale"
    try:
        resp = client.post(
            f"{base}{path}",
            headers=_signed_headers(secret, "POST", path),
            timeout=10.0,
        )
        if resp.status_code != 200:
            logger.warning("[pretriage] expire-stale returned HTTP %s", resp.status_code)
            return []
        payload = resp.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        raw_ids = data.get("caseIds") if isinstance(data, dict) else None
        if isinstance(raw_ids, list):
            return [int(cid) for cid in raw_ids if str(cid).isdigit()]
    except (httpx.HTTPError, ValueError):
        logger.warning("[pretriage] expire-stale request failed", exc_info=True)
    return []


def _fetch_pending(
    client: httpx.Client,
    base: str,
    secret: str,
) -> list[dict[str, Any]]:
    path = "/api/v1/internal/escalations/pending-pretriage"
    try:
        resp = client.get(
            f"{base}{path}",
            headers=_signed_headers(secret, "GET", path),
            timeout=10.0,
        )
        if resp.status_code != 200:
            logger.warning("[pretriage] pending-pretriage returned HTTP %s", resp.status_code)
            return []
        payload = resp.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
    except (httpx.HTTPError, ValueError):
        logger.warning("[pretriage] pending-pretriage request failed", exc_info=True)
    return []


def _call_auto_approve(
    client: httpx.Client,
    base: str,
    secret: str,
    *,
    case_id: int,
    version: int,
    note: str,
) -> bool:
    path = f"/api/v1/internal/escalations/{case_id}/auto-approve"
    body = json.dumps(
        {"version": version, "note": note}, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    try:
        resp = client.post(
            f"{base}{path}",
            content=body,
            headers=_signed_headers(
                secret, "POST", path, body, content_type="application/json"
            ),
            timeout=10.0,
        )
        if resp.status_code == 200:
            return True
        logger.info(
            "[pretriage] auto-approve case=%s returned HTTP %s", case_id, resp.status_code
        )
    except httpx.HTTPError:
        logger.warning("[pretriage] auto-approve case=%s failed", case_id, exc_info=True)
    return False


async def _load_rules_and_record(
    store: StewardStore | None,
    owner_uid: int,
    *,
    entries: list[LedgerEntry] | None = None,
) -> list[MemoryItem]:
    if store is None:
        return []
    await store.setup()
    if entries:
        for entry in entries:
            await store.append_ledger(entry)
        return []
    return await store.list_memory(owner_uid, kind="rule", active_only=True)


def run_escalation_maintenance_sweep(
    *,
    store: StewardStore | None = None,
    owner_uid: int = 1,
    http_client: httpx.Client | None = None,
) -> PretriageSweepResult:
    """Run one deterministic TTL expiry sweep + opt-in whitelist pre-triage pass."""
    result = PretriageSweepResult()
    secret = _internal_secret()
    if not secret:
        logger.debug("[pretriage] INTERNAL_MESSAGE_SECRET not configured; skipping sweep")
        return result

    base = _host_base_url()
    own_client = http_client is None
    client = http_client or httpx.Client(trust_env=False, timeout=10.0)
    ledger_entries: list[LedgerEntry] = []

    try:
        expired_ids = _expire_stale(client, base, secret)
        result.expired_count = len(expired_ids)
        if expired_ids:
            ledger_entries.append(
                LedgerEntry(
                    owner_uid=owner_uid,
                    trigger_type="heartbeat",
                    category="support",
                    autonomy_level="L1",
                    summary=f"已自动将 {len(expired_ids)} 条超时异步协作申请转为常规工单。",
                    target_ref=",".join(f"case#{cid}" for cid in expired_ids[:10]),
                    action_taken="expire_stale_escalations",
                )
            )

        pending = _fetch_pending(client, base, secret)
        result.evaluated_count = len(pending)
        if pending:
            rules = asyncio.run(_load_rules_and_record(store, owner_uid)) if store else []
            for case in pending:
                case_id = int(case.get("caseId") or 0)
                category = str(case.get("category") or "").strip().lower()
                version = int(case.get("version") or 0)
                rule = parse_pretriage_rule(rules, category)
                approved, reason = evaluate_pretriage_case(case, rule)
                if approved:
                    note = "命中低风险白名单规则（账号状态正常且近期无驳回），已自动重置对话额度。"
                    if _call_auto_approve(
                        client, base, secret, case_id=case_id, version=version, note=note
                    ):
                        result.auto_approved_ids.append(case_id)
                        ledger_entries.append(
                            LedgerEntry(
                                owner_uid=owner_uid,
                                trigger_type="event",
                                category="quota",
                                autonomy_level="L2",
                                summary=f"白名单预审自动通过协作申请 #{case_id}（{category}）。",
                                target_ref=f"case#{case_id}",
                                action_taken="pretriage_auto_approve",
                            )
                        )
                elif reason == "unsafe_or_injection_payload":
                    result.blocked_unsafe_ids.append(case_id)
                    ledger_entries.append(
                        LedgerEntry(
                            owner_uid=owner_uid,
                            trigger_type="event",
                            category="support",
                            autonomy_level="L0",
                            summary=f"协作申请 #{case_id} 触发越权/注入特征守卫，已拦留人工审理。",
                            target_ref=f"case#{case_id}",
                            action_taken="pretriage_blocked_unsafe",
                        )
                    )
                else:
                    result.held_for_human_ids.append(case_id)

        if ledger_entries and store is not None:
            asyncio.run(_load_rules_and_record(store, owner_uid, entries=ledger_entries))
    finally:
        if own_client:
            client.close()

    return result
