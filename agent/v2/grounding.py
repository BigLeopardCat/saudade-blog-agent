"""Zero-latency article-link grounding check to catch hallucinated `/article/<id>` 404s."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any

# Matches `/article/123` links (excluding query/fragment tails) and `#123` card headers.
_ARTICLE_URL_RE = re.compile(r"(?<![A-Za-z0-9_-])/article/([1-9]\d*)(?![0-9])")
_CARD_ID_RE = re.compile(r"\[#([1-9]\d*)\s+")
_HASH_ARTICLE_RE = re.compile(r"(?:文章|草稿)\s*#([1-9]\d*)")

ArticleExistsFn = Callable[[int], Awaitable[bool | None]]


def extract_article_url_ids(text: str) -> list[int]:
    """Return ordered unique article IDs referenced via `/article/<id>` URLs in `text`."""
    if not text:
        return []
    seen: list[int] = []
    for match in _ARTICLE_URL_RE.finditer(text):
        aid = int(match.group(1))
        if aid not in seen:
            seen.append(aid)
    return seen


def extract_verified_article_ids(text: str) -> set[int]:
    """Extract verified article IDs from tool output, user text, or catalog listings."""
    if not text:
        return set()
    ids: set[int] = set(extract_article_url_ids(text))
    for pattern in (_CARD_ID_RE, _HASH_ARTICLE_RE):
        for match in pattern.finditer(text):
            ids.add(int(match.group(1)))
    return ids


def extract_page_article_ids(page_context: Mapping[str, Any] | None) -> set[int]:
    """Extract verified article IDs from the caller's current browser page context."""
    if not isinstance(page_context, Mapping):
        return set()
    ids: set[int] = set()
    raw_id = page_context.get("article_id")
    if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
        ids.add(raw_id)
    for key in ("url", "current_url", "path"):
        val = page_context.get(key)
        if isinstance(val, str):
            ids.update(extract_article_url_ids(val))
    return ids


def find_unverified_article_ids(
    reply: str,
    verified_ids: Iterable[int],
) -> list[int]:
    """Return `/article/<id>` IDs in `reply` that were not observed in `verified_ids`."""
    known = set(verified_ids)
    return [aid for aid in extract_article_url_ids(reply) if aid not in known]


async def verify_unverified_article_links(
    candidate_ids: Iterable[int],
    checker: ArticleExistsFn | None,
    *,
    max_checks: int = 3,
) -> list[int]:
    """Confirm which unverified article IDs are genuinely missing (404).

    Fail-open on network errors (`None` or exception) so transient host blips never
    cause false-positive warnings.
    """
    if checker is None:
        return []
    missing: list[int] = []
    for aid in list(dict.fromkeys(candidate_ids))[: max(1, max_checks)]:
        try:
            exists = await checker(aid)
        except Exception:  # noqa: BLE001
            continue
        if exists is False:
            missing.append(aid)
    return missing


def format_dead_link_notice(missing_ids: Iterable[int]) -> str:
    """Build a short honest correction suffix when hallucinated 404 article links are caught."""
    ids = list(dict.fromkeys(missing_ids))
    if not ids:
        return ""
    links = "、".join(f"`/article/{aid}`" for aid in ids[:3])
    return (
        f"\n\n> 提示：系统核验发现上述链接 {links} 暂不可访问，"
        "请以站内搜索或归档页为准。"
    )
