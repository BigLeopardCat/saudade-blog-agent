"""Structured Business Playbook (KB + Agent SOP + Micro-Tour links) per ADR-0044.

Loads a lightweight declarative JSON catalog (hot-reloaded via mtime cache),
enforces strict role Fail-Closed filtering, and ranks Top-K entries using
weighted trigger/domain/text matching + jieba Chinese tokenization.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import jieba

from agent.v2.state import Role
from config.settings import settings

_REPO_PLAYBOOK_PATH = Path(__file__).resolve().parents[3] / "deploy" / "business-playbook.json"
_MAX_KB_CHARS = 900
_TOKEN_RE = re.compile(r"[a-z0-9_-]+|[\u4e00-\u9fff]+")

_playbook_cache: tuple[str, float, list[dict[str, Any]]] | None = None


def _role_audience(role: Role) -> str:
    if role.is_admin:
        return "admin"
    if role is Role.USER:
        return "user"
    return "visitor"


def _load_entries() -> list[dict[str, Any]]:
    """Load playbook entries from BUSINESS_PLAYBOOK_FILE or repo default with mtime cache."""
    global _playbook_cache
    configured = (settings.business_playbook_file or "").strip()
    candidates = [Path(configured)] if configured else []
    candidates.append(_REPO_PLAYBOOK_PATH)

    for path in candidates:
        try:
            if not path.is_file():
                continue
            key = str(path)
            mtime = path.stat().st_mtime
            if _playbook_cache and _playbook_cache[0] == key and _playbook_cache[1] == mtime:
                return _playbook_cache[2]
            parsed = json.loads(path.read_text(encoding="utf-8"))
            raw_entries = parsed.get("entries") if isinstance(parsed, dict) else None
            if isinstance(raw_entries, list):
                entries = [e for e in raw_entries if isinstance(e, dict)]
                _playbook_cache = (key, mtime, entries)
                return entries
        except Exception:
            continue
    return []


def _tokenize(text: str) -> set[str]:
    lowered = text.strip().lower()
    if not lowered:
        return set()
    tokens: set[str] = set()
    for part in _TOKEN_RE.findall(lowered):
        if len(part) >= 2:
            tokens.add(part)
        if re.search(r"[\u4e00-\u9fff]", part):
            for seg in jieba.cut_for_search(part):
                s = seg.strip()
                if len(s) >= 2:
                    tokens.add(s)
    return tokens


def _score_entry(entry: dict[str, Any], query_lower: str, query_tokens: set[str]) -> float:
    triggers = [str(t).strip().lower() for t in (entry.get("triggers") or []) if str(t).strip()]
    eid = str(entry.get("id") or "").strip().lower()
    domain = str(entry.get("domain") or "").strip().lower()
    summary = str(entry.get("summary") or "").lower()
    answer = str(entry.get("answer") or "").lower()

    score = 0.0
    for trig in triggers:
        if trig in query_lower or (len(query_lower) >= 2 and query_lower in trig):
            score += 6.0
        else:
            trig_tokens = _tokenize(trig)
            overlap = len(query_tokens & trig_tokens)
            if overlap:
                score += 3.0 * overlap

    if query_lower and (query_lower in eid or query_lower in domain):
        score += 4.0
    for tok in query_tokens:
        if tok in eid or tok in domain:
            score += 2.0
        if tok in summary:
            score += 1.2
        if tok in answer:
            score += 1.0
    return score


def search_business_playbook(query: str, *, role: Role, top_k: int = 3) -> str:
    """Search role-eligible business playbook entries and return concise Markdown (<= 900 chars)."""
    audience = _role_audience(role)
    eligible = [
        e
        for e in _load_entries()
        if audience in (e.get("audience") or ["visitor", "user", "admin"])
    ]
    if not eligible:
        return "当前暂无可用的站内业务知识条目。"

    q = query.strip().lower()
    if not q:
        lines = ["### 站内业务知识目录（可带 query 关键词精查）"]
        for item in eligible[:8]:
            eid = str(item.get("id") or "")
            summary = str(item.get("summary") or "")
            tid = str(item.get("tour_id") or "")
            tour_hint = f" · 微导览 `{tid}`" if tid else ""
            lines.append(f"- `{eid}`：{summary}{tour_hint}")
        return "\n".join(lines)[:_MAX_KB_CHARS]

    q_tokens = _tokenize(q)
    scored: list[tuple[float, dict[str, Any]]] = []
    for entry in eligible:
        sc = _score_entry(entry, q, q_tokens)
        if sc > 0:
            scored.append((sc, entry))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    hits = [entry for _, entry in scored[: max(1, min(top_k, 3))]]

    if not hits:
        return (
            f"未在当前角色可用的业务知识库中命中「{query.strip()}」。"
            "可尝试换个关键词，或调 `browse_site(resource='faq')` / `resource='tours'` 查看。"
        )

    blocks: list[str] = [
        "### 站内业务知识与行动指南（SOP 仅供内部执行决策，勿原文照搬给用户）"
    ]
    used = len(blocks[0])
    for item in hits:
        eid = str(item.get("id") or "")
        answer = str(item.get("answer") or "").strip()
        sop = str(item.get("agent_sop") or "").strip()
        tid = str(item.get("tour_id") or "").strip()
        parts = [f"\n**[{eid}]**", f"- 业务说明：{answer}"]
        if sop:
            parts.append(f"- 推荐做法（SOP）：{sop}")
        if tid:
            parts.append(
                f"- 可用微导览：`{tid}`"
                f"（同意后调 `page_action(action='tour', target='{tid}')`）"
            )
        block = "\n".join(parts)
        if used + len(block) > _MAX_KB_CHARS and len(blocks) > 1:
            break
        blocks.append(block)
        used += len(block)
    return "\n".join(blocks)[:_MAX_KB_CHARS]
