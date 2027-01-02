"""Tenant-isolated cross-session user long-term memory store (PostgreSQL + pgvector).

Design invariants:
- Strict tenant boundary: every read, write, and delete requires `owner_uid > 0`.
  Anonymous visitors (`uid == 0`) never persist or recall long-term memory.
- Strict secret redaction on write (`profile="strict"`) + per-user bounded cap (`20` items)
  so prompt context never bloats or leaks credentials.
- Ephemeral tail recall: injected into the latest turn's volatile context block rather than
  the System Prompt so LLM KV Prompt Cache prefix hits remain untouched.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import math
import re
import weakref
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from pgvector import Vector
from pgvector.psycopg import register_vector_async
from pydantic import BaseModel, Field

from agent.v2.redaction import redact_secrets

logger = logging.getLogger(__name__)

MemoryNamespace = Literal["preference", "interest", "context"]
VALID_MEMORY_NAMESPACES: frozenset[str] = frozenset({"preference", "interest", "context"})
MAX_MEMORIES_PER_USER = 20
MAX_MEMORY_CONTENT_CHARS = 220
MAX_MEMORY_KEY_CHARS = 64

EmbedOneFn = Callable[[str, Literal["document", "query"]], Awaitable[list[float] | None]]

_PG_USER_MEMORY_SCHEMA = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS agent_user_memory (
    owner_uid  INTEGER NOT NULL,
    namespace  TEXT NOT NULL,
    mem_key    TEXT NOT NULL,
    content    TEXT NOT NULL,
    embedding  VECTOR,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (owner_uid, namespace, mem_key)
);
CREATE INDEX IF NOT EXISTS agent_user_memory_owner_idx
    ON agent_user_memory (owner_uid, updated_at DESC);
"""

_KEY_CLEAN_RE = re.compile(r"[^a-zA-Z0-9_\u4e00-\u9fff.-]+")
_INTEREST_HINT_RE = re.compile(
    r"(?:喜欢|关注|学习|研究|兴趣|领域|方向|技术栈|擅长|常用|用\s*[A-Za-z])"
)
_PREF_HINT_RE = re.compile(
    r"(?:风格|语气|简洁|详细|称呼|格式|偏好|习惯|不要|尽量|代码|英文|中文|深色|浅色)"
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (na * nb)


def sanitize_memory_key(raw: str) -> str:
    """Normalize a memory key into a compact, safe identifier."""
    cleaned = _KEY_CLEAN_RE.sub("_", raw.strip()).strip("_").lower()
    return cleaned[:MAX_MEMORY_KEY_CHARS]


def sanitize_memory_content(raw: str) -> str:
    """Strip control characters, redact secrets, and cap memory content length."""
    single = " ".join(
        "".join(ch for ch in str(raw or "") if ord(ch) >= 32 and ord(ch) != 127).split()
    )
    if not single:
        return ""
    return redact_secrets(single, profile="strict")[:MAX_MEMORY_CONTENT_CHARS].strip()


def _split_namespace_prefix(raw: str) -> tuple[MemoryNamespace | None, str]:
    if ":" not in raw:
        return None, raw
    cand_ns, rest = raw.split(":", 1)
    cand_ns_l = cand_ns.strip().lower()
    if cand_ns_l in VALID_MEMORY_NAMESPACES:
        return cand_ns_l, rest.strip()  # type: ignore[return-value]
    return None, raw


def _infer_namespace(content: str) -> MemoryNamespace:
    if _PREF_HINT_RE.search(content):
        return "preference"
    if _INTEREST_HINT_RE.search(content):
        return "interest"
    return "context"


def parse_memory_spec(raw: str) -> tuple[MemoryNamespace, str, str] | None:
    """Parse `namespace:key=content`, `key=content`, or freeform text into `(ns, key, content)`."""
    text = raw.strip()
    if not text:
        return None
    ns: MemoryNamespace | None = None
    key = ""
    content = text

    if "=" in text:
        lhs, rhs = text.split("=", 1)
        if rhs.strip():
            content = rhs.strip()
            ns, key_raw = _split_namespace_prefix(lhs.strip())
            key = sanitize_memory_key(key_raw)
    else:
        ns_opt, rest = _split_namespace_prefix(text)
        if ns_opt is not None and rest:
            ns, content = ns_opt, rest

    safe_content = sanitize_memory_content(content)
    if not safe_content:
        return None
    resolved_ns = ns or _infer_namespace(safe_content)
    if not key:
        digest = hashlib.sha256(safe_content.encode("utf-8")).hexdigest()[:8]
        key = f"note_{digest}"
    return resolved_ns, key, safe_content


def parse_forget_spec(raw: str) -> tuple[MemoryNamespace | None, str]:
    """Parse `all`, `namespace:key`, or bare `key` for forgetting user memories."""
    text = raw.strip()
    if not text:
        return None, ""
    if text.lower() in {"all", "*", "全部"}:
        return None, "*"
    if ":" in text:
        cand_ns, cand_key = text.split(":", 1)
        cand_ns_l = cand_ns.strip().lower()
        if cand_ns_l in VALID_MEMORY_NAMESPACES:
            return cand_ns_l, sanitize_memory_key(cand_key)  # type: ignore[return-value]
    return None, sanitize_memory_key(text)


class UserMemoryItem(BaseModel):
    """One persistent, user-owned long-term memory entry."""

    owner_uid: int = Field(..., gt=0)
    namespace: MemoryNamespace = "preference"
    mem_key: str = Field(..., min_length=1, max_length=MAX_MEMORY_KEY_CHARS)
    content: str = Field(..., min_length=1, max_length=MAX_MEMORY_CONTENT_CHARS)
    updated_at: str = Field(default_factory=_utc_now_iso)
    embedding: list[float] | None = Field(default=None, exclude=True)


class UserMemoryStore(Protocol):
    """Persistence & hybrid recall contract for cross-session user memory."""

    async def setup(self) -> None: ...

    async def upsert(
        self,
        owner_uid: int,
        *,
        namespace: MemoryNamespace,
        mem_key: str,
        content: str,
        embedding: Sequence[float] | None = None,
    ) -> UserMemoryItem: ...

    async def list_for_user(
        self,
        owner_uid: int,
        *,
        namespace: MemoryNamespace | None = None,
    ) -> list[UserMemoryItem]: ...

    async def delete(
        self,
        owner_uid: int,
        *,
        mem_key: str,
        namespace: MemoryNamespace | None = None,
    ) -> int: ...

    async def clear_user(self, owner_uid: int) -> int: ...

    async def recall_for_turn(
        self,
        owner_uid: int,
        *,
        query_vector: Sequence[float] | None = None,
        max_prefs: int = 3,
        max_semantic: int = 3,
    ) -> list[UserMemoryItem]: ...


def _select_memories_for_turn(
    rows: Sequence[UserMemoryItem],
    *,
    query_vector: Sequence[float] | None,
    max_prefs: int,
    max_semantic: int,
) -> list[UserMemoryItem]:
    ordered = sorted(rows, key=lambda x: x.updated_at, reverse=True)
    prefs = [m for m in ordered if m.namespace == "preference"][: max(0, max_prefs)]
    others = [m for m in ordered if m.namespace != "preference"]
    if not others or max_semantic <= 0:
        return prefs
    if query_vector is not None:
        scored = [
            (
                _cosine(query_vector, m.embedding) if m.embedding is not None else 0.0,
                m.updated_at,
                m,
            )
            for m in others
        ]
        scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
        chosen_others = [m for _, _, m in scored[:max_semantic]]
    else:
        chosen_others = others[:max_semantic]
    return [*prefs, *chosen_others]


class InMemoryUserMemoryStore:
    """In-memory `UserMemoryStore` for offline unit tests and non-PG setups."""

    def __init__(self) -> None:
        self._items: dict[tuple[int, str, str], UserMemoryItem] = {}

    async def setup(self) -> None:
        return None

    async def upsert(
        self,
        owner_uid: int,
        *,
        namespace: MemoryNamespace,
        mem_key: str,
        content: str,
        embedding: Sequence[float] | None = None,
    ) -> UserMemoryItem:
        if owner_uid <= 0:
            raise ValueError("owner_uid must be positive")
        clean_key = sanitize_memory_key(mem_key)
        clean_content = sanitize_memory_content(content)
        if not clean_key or not clean_content:
            raise ValueError("memory key and content must be non-empty")
        item = UserMemoryItem(
            owner_uid=owner_uid,
            namespace=namespace,
            mem_key=clean_key,
            content=clean_content,
            updated_at=_utc_now_iso(),
            embedding=list(embedding) if embedding is not None else None,
        )
        self._items[(owner_uid, namespace, clean_key)] = item
        # Enforce bounded per-user cap by evicting oldest entries.
        user_rows = sorted(
            (m for m in self._items.values() if m.owner_uid == owner_uid),
            key=lambda x: x.updated_at,
            reverse=True,
        )
        for stale in user_rows[MAX_MEMORIES_PER_USER:]:
            self._items.pop((owner_uid, stale.namespace, stale.mem_key), None)
        return item

    async def list_for_user(
        self,
        owner_uid: int,
        *,
        namespace: MemoryNamespace | None = None,
    ) -> list[UserMemoryItem]:
        if owner_uid <= 0:
            return []
        rows = [
            m
            for m in self._items.values()
            if m.owner_uid == owner_uid and (namespace is None or m.namespace == namespace)
        ]
        rows.sort(key=lambda x: x.updated_at, reverse=True)
        return rows

    async def delete(
        self,
        owner_uid: int,
        *,
        mem_key: str,
        namespace: MemoryNamespace | None = None,
    ) -> int:
        if owner_uid <= 0:
            return 0
        clean_key = sanitize_memory_key(mem_key)
        removed = 0
        for key in list(self._items):
            uid, ns, mk = key
            if uid == owner_uid and mk == clean_key and (namespace is None or ns == namespace):
                del self._items[key]
                removed += 1
        return removed

    async def clear_user(self, owner_uid: int) -> int:
        if owner_uid <= 0:
            return 0
        removed = 0
        for key in list(self._items):
            if key[0] == owner_uid:
                del self._items[key]
                removed += 1
        return removed

    async def recall_for_turn(
        self,
        owner_uid: int,
        *,
        query_vector: Sequence[float] | None = None,
        max_prefs: int = 3,
        max_semantic: int = 3,
    ) -> list[UserMemoryItem]:
        rows = await self.list_for_user(owner_uid)
        return _select_memories_for_turn(
            rows,
            query_vector=query_vector,
            max_prefs=max_prefs,
            max_semantic=max_semantic,
        )


def _row_to_item(row: dict[str, Any]) -> UserMemoryItem:
    raw_updated = row.get("updated_at")
    updated = (
        raw_updated.astimezone(UTC).isoformat(timespec="seconds")
        if isinstance(raw_updated, datetime)
        else str(raw_updated or _utc_now_iso())
    )
    raw_emb = row.get("embedding")
    emb: list[float] | None = None
    if raw_emb is not None:
        with contextlib.suppress(TypeError, ValueError):
            emb = [float(x) for x in raw_emb]
    ns_val = str(row.get("namespace") or "preference")
    ns: MemoryNamespace = (
        ns_val  # type: ignore[assignment]
        if ns_val in VALID_MEMORY_NAMESPACES
        else "preference"
    )
    return UserMemoryItem(
        owner_uid=int(row["owner_uid"]),
        namespace=ns,
        mem_key=str(row["mem_key"]),
        content=str(row["content"]),
        updated_at=updated,
        embedding=emb,
    )


class PostgresUserMemoryStore:
    """PostgreSQL `UserMemoryStore` sharing the checkpointer's `AsyncConnectionPool`."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool
        self._registered_conns: weakref.WeakSet[Any] = weakref.WeakSet()

    async def _register_vector(self, conn: Any) -> None:
        if not hasattr(conn, "adapters") or conn in self._registered_conns:
            return
        await register_vector_async(conn)
        with contextlib.suppress(TypeError):
            self._registered_conns.add(conn)

    async def setup(self) -> None:
        stmts = [s.strip() for s in _PG_USER_MEMORY_SCHEMA.split(";") if s.strip()]
        async with self._pool.connection() as conn:
            for stmt in stmts:
                await conn.execute(stmt)
            await self._register_vector(conn)

    async def upsert(
        self,
        owner_uid: int,
        *,
        namespace: MemoryNamespace,
        mem_key: str,
        content: str,
        embedding: Sequence[float] | None = None,
    ) -> UserMemoryItem:
        if owner_uid <= 0:
            raise ValueError("owner_uid must be positive")
        clean_key = sanitize_memory_key(mem_key)
        clean_content = sanitize_memory_content(content)
        if not clean_key or not clean_content:
            raise ValueError("memory key and content must be non-empty")
        vec_param = Vector(list(embedding)) if embedding is not None else None
        sql = """
            INSERT INTO agent_user_memory (
                owner_uid, namespace, mem_key, content, embedding, updated_at
            ) VALUES (%s, %s, %s, %s, %s::vector, now())
            ON CONFLICT (owner_uid, namespace, mem_key) DO UPDATE
                SET content = EXCLUDED.content,
                    embedding = EXCLUDED.embedding,
                    updated_at = now()
            RETURNING owner_uid, namespace, mem_key, content, updated_at
        """
        prune_sql = """
            DELETE FROM agent_user_memory
            WHERE owner_uid = %s
              AND (namespace, mem_key) NOT IN (
                  SELECT namespace, mem_key
                  FROM agent_user_memory
                  WHERE owner_uid = %s
                  ORDER BY updated_at DESC
                  LIMIT %s
              )
        """
        async with self._pool.connection() as conn, conn.transaction():
            await self._register_vector(conn)
            cur = await conn.execute(
                sql, (owner_uid, namespace, clean_key, clean_content, vec_param)
            )
            row = await cur.fetchone()
            await conn.execute(prune_sql, (owner_uid, owner_uid, MAX_MEMORIES_PER_USER))
        return _row_to_item(row) if row else UserMemoryItem(
            owner_uid=owner_uid,
            namespace=namespace,
            mem_key=clean_key,
            content=clean_content,
        )

    async def list_for_user(
        self,
        owner_uid: int,
        *,
        namespace: MemoryNamespace | None = None,
    ) -> list[UserMemoryItem]:
        if owner_uid <= 0:
            return []
        async with self._pool.connection() as conn:
            await self._register_vector(conn)
            if namespace is not None:
                cur = await conn.execute(
                    """
                    SELECT owner_uid, namespace, mem_key, content, embedding, updated_at
                    FROM agent_user_memory
                    WHERE owner_uid = %s AND namespace = %s
                    ORDER BY updated_at DESC
                    LIMIT %s
                    """,
                    (owner_uid, namespace, MAX_MEMORIES_PER_USER),
                )
            else:
                cur = await conn.execute(
                    """
                    SELECT owner_uid, namespace, mem_key, content, embedding, updated_at
                    FROM agent_user_memory
                    WHERE owner_uid = %s
                    ORDER BY updated_at DESC
                    LIMIT %s
                    """,
                    (owner_uid, MAX_MEMORIES_PER_USER),
                )
            rows = await cur.fetchall()
        return [_row_to_item(r) for r in rows]

    async def delete(
        self,
        owner_uid: int,
        *,
        mem_key: str,
        namespace: MemoryNamespace | None = None,
    ) -> int:
        if owner_uid <= 0:
            return 0
        clean_key = sanitize_memory_key(mem_key)
        async with self._pool.connection() as conn:
            if namespace is not None:
                cur = await conn.execute(
                    "DELETE FROM agent_user_memory "
                    "WHERE owner_uid = %s AND namespace = %s AND mem_key = %s",
                    (owner_uid, namespace, clean_key),
                )
            else:
                cur = await conn.execute(
                    "DELETE FROM agent_user_memory WHERE owner_uid = %s AND mem_key = %s",
                    (owner_uid, clean_key),
                )
            return int(cur.rowcount or 0)

    async def clear_user(self, owner_uid: int) -> int:
        if owner_uid <= 0:
            return 0
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "DELETE FROM agent_user_memory WHERE owner_uid = %s", (owner_uid,)
            )
            return int(cur.rowcount or 0)

    async def recall_for_turn(
        self,
        owner_uid: int,
        *,
        query_vector: Sequence[float] | None = None,
        max_prefs: int = 3,
        max_semantic: int = 3,
    ) -> list[UserMemoryItem]:
        rows = await self.list_for_user(owner_uid)
        return _select_memories_for_turn(
            rows,
            query_vector=query_vector,
            max_prefs=max_prefs,
            max_semantic=max_semantic,
        )
