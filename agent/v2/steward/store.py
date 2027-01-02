"""PostgreSQL & in-memory persistence for operator memory, audit ledger, and proposals."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from agent.v2.steward.models import (
    LedgerEntry,
    MemoryItem,
    MemoryKind,
    ProposalStatus,
    StewardProposal,
    utc_now_iso,
)

_PG_STEWARD_SCHEMA = """
CREATE TABLE IF NOT EXISTS steward_ledger (
    id              BIGSERIAL PRIMARY KEY,
    owner_uid       INTEGER NOT NULL,
    run_id          TEXT NOT NULL,
    occurred_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    trigger_type    TEXT NOT NULL,
    category        TEXT NOT NULL,
    autonomy_level  TEXT NOT NULL,
    summary         TEXT NOT NULL,
    target_ref      TEXT NOT NULL DEFAULT '',
    action_taken    TEXT NOT NULL DEFAULT '',
    undo_payload    JSONB,
    reported_at     TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS steward_ledger_owner_time_idx
    ON steward_ledger (owner_uid, occurred_at DESC);

CREATE TABLE IF NOT EXISTS steward_memory (
    id              BIGSERIAL PRIMARY KEY,
    owner_uid       INTEGER NOT NULL,
    kind            TEXT NOT NULL,
    key             TEXT NOT NULL,
    content         TEXT NOT NULL,
    meta            JSONB NOT NULL DEFAULT '{}'::jsonb,
    confidence      REAL NOT NULL DEFAULT 1.0,
    source          TEXT NOT NULL DEFAULT 'explicit_admin',
    active          BOOLEAN NOT NULL DEFAULT TRUE,
    expires_at      TIMESTAMPTZ,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (owner_uid, kind, key)
);
ALTER TABLE steward_memory ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS steward_proposal (
    id              TEXT PRIMARY KEY,
    owner_uid       INTEGER NOT NULL,
    run_id          TEXT NOT NULL,
    priority        TEXT NOT NULL DEFAULT 'P1',
    category        TEXT NOT NULL,
    title           TEXT NOT NULL,
    rationale       TEXT NOT NULL,
    recommended_op  JSONB NOT NULL DEFAULT '{}'::jsonb,
    alternatives    JSONB NOT NULL DEFAULT '[]'::jsonb,
    status          TEXT NOT NULL DEFAULT 'pending',
    admin_feedback  TEXT NOT NULL DEFAULT '',
    expires_at      TIMESTAMPTZ NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at     TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS steward_proposal_owner_status_idx
    ON steward_proposal (owner_uid, status, created_at DESC);

CREATE TABLE IF NOT EXISTS steward_state (
    owner_uid       INTEGER NOT NULL,
    state_key       TEXT NOT NULL,
    state_value     JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (owner_uid, state_key)
);
"""


def _iso(val: Any) -> str:
    if isinstance(val, datetime):
        return val.astimezone(UTC).isoformat(timespec="seconds")
    return str(val) if val is not None else utc_now_iso()


def _iso_opt(val: Any) -> str | None:
    if val is None:
        return None
    return _iso(val)


def _is_unexpired(expires_at: str | None, now: datetime) -> bool:
    if not expires_at:
        return True
    try:
        dt = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        return dt > now
    except ValueError:
        return True


class StewardStore(Protocol):
    """Persistence contract for Steward ledger, memory, proposals, and cooldown state."""

    async def setup(self) -> None: ...

    async def append_ledger(self, entry: LedgerEntry) -> LedgerEntry: ...

    async def list_ledger(
        self, owner_uid: int, *, days: int = 3, limit: int = 30
    ) -> list[LedgerEntry]: ...

    async def mark_ledger_reported(self, entry_ids: list[int]) -> None: ...

    async def upsert_memory(self, item: MemoryItem) -> MemoryItem: ...

    async def list_memory(
        self,
        owner_uid: int,
        *,
        kind: MemoryKind | None = None,
        active_only: bool = True,
    ) -> list[MemoryItem]: ...

    async def list_active_directives(self, *, limit: int = 6) -> list[MemoryItem]: ...

    async def delete_memory(self, owner_uid: int, *, kind: MemoryKind, key: str) -> bool: ...

    async def create_proposal(self, proposal: StewardProposal) -> StewardProposal: ...

    async def get_proposal(self, owner_uid: int, proposal_id: str) -> StewardProposal | None: ...

    async def list_proposals(
        self,
        owner_uid: int,
        *,
        status: ProposalStatus | None = "pending",
        limit: int = 20,
    ) -> list[StewardProposal]: ...

    async def resolve_proposal(
        self,
        owner_uid: int,
        proposal_id: str,
        *,
        status: ProposalStatus,
        feedback: str = "",
    ) -> StewardProposal | None: ...

    async def get_state(self, owner_uid: int, state_key: str) -> dict[str, Any] | None: ...

    async def set_state(self, owner_uid: int, state_key: str, value: dict[str, Any]) -> None: ...


class InMemoryStewardStore:
    """Offline/unit-test `StewardStore` implementation."""

    def __init__(self) -> None:
        self._ledger: list[LedgerEntry] = []
        self._next_ledger_id = 1
        self._memory: dict[tuple[int, str, str], MemoryItem] = {}
        self._next_mem_id = 1
        self._proposals: dict[str, StewardProposal] = {}
        self._state: dict[tuple[int, str], dict[str, Any]] = {}

    async def setup(self) -> None:
        return None

    async def append_ledger(self, entry: LedgerEntry) -> LedgerEntry:
        saved = entry.model_copy(update={"id": self._next_ledger_id})
        self._next_ledger_id += 1
        self._ledger.append(saved)
        return saved

    async def list_ledger(
        self, owner_uid: int, *, days: int = 3, limit: int = 30
    ) -> list[LedgerEntry]:
        cutoff = (datetime.now(UTC) - timedelta(days=max(1, days))).isoformat(timespec="seconds")
        rows = [
            e
            for e in reversed(self._ledger)
            if e.owner_uid == owner_uid and e.occurred_at >= cutoff
        ]
        return rows[: max(1, limit)]

    async def mark_ledger_reported(self, entry_ids: list[int]) -> None:
        id_set = set(entry_ids)
        now = utc_now_iso()
        for idx, entry in enumerate(self._ledger):
            if entry.id in id_set and entry.reported_at is None:
                self._ledger[idx] = entry.model_copy(update={"reported_at": now})

    async def upsert_memory(self, item: MemoryItem) -> MemoryItem:
        k = (item.owner_uid, item.kind, item.key)
        existing = self._memory.get(k)
        mid = existing.id if existing else self._next_mem_id
        if existing is None:
            self._next_mem_id += 1
        saved = item.model_copy(update={"id": mid, "updated_at": utc_now_iso()})
        self._memory[k] = saved
        return saved

    async def list_memory(
        self,
        owner_uid: int,
        *,
        kind: MemoryKind | None = None,
        active_only: bool = True,
    ) -> list[MemoryItem]:
        now = datetime.now(UTC)
        rows = [
            m
            for m in self._memory.values()
            if m.owner_uid == owner_uid
            and (kind is None or m.kind == kind)
            and (not active_only or m.active)
            and (not active_only or _is_unexpired(m.expires_at, now))
        ]
        return sorted(rows, key=lambda x: x.updated_at, reverse=True)

    async def list_active_directives(self, *, limit: int = 6) -> list[MemoryItem]:
        now = datetime.now(UTC)
        rows = [
            m
            for m in self._memory.values()
            if m.kind == "directive"
            and m.active
            and _is_unexpired(m.expires_at, now)
        ]
        rows.sort(key=lambda x: x.updated_at, reverse=True)
        return rows[: max(1, limit)]

    async def delete_memory(self, owner_uid: int, *, kind: MemoryKind, key: str) -> bool:
        return self._memory.pop((owner_uid, kind, key), None) is not None

    async def create_proposal(self, proposal: StewardProposal) -> StewardProposal:
        saved = proposal.model_copy(deep=True)
        self._proposals[saved.id] = saved
        return saved

    async def get_proposal(self, owner_uid: int, proposal_id: str) -> StewardProposal | None:
        prop = self._proposals.get(proposal_id)
        if prop is None or prop.owner_uid != owner_uid:
            return None
        return prop.model_copy(deep=True)

    async def list_proposals(
        self,
        owner_uid: int,
        *,
        status: ProposalStatus | None = "pending",
        limit: int = 20,
    ) -> list[StewardProposal]:
        rows = [
            p.model_copy(deep=True)
            for p in self._proposals.values()
            if p.owner_uid == owner_uid and (status is None or p.status == status)
        ]
        rows.sort(key=lambda x: x.created_at, reverse=True)
        return rows[: max(1, limit)]

    async def resolve_proposal(
        self,
        owner_uid: int,
        proposal_id: str,
        *,
        status: ProposalStatus,
        feedback: str = "",
    ) -> StewardProposal | None:
        prop = self._proposals.get(proposal_id)
        if prop is None or prop.owner_uid != owner_uid or prop.status != "pending":
            return None
        updated = prop.model_copy(
            update={
                "status": status,
                "admin_feedback": feedback.strip(),
                "resolved_at": utc_now_iso(),
            }
        )
        self._proposals[proposal_id] = updated
        return updated.model_copy(deep=True)

    async def get_state(self, owner_uid: int, state_key: str) -> dict[str, Any] | None:
        val = self._state.get((owner_uid, state_key))
        return dict(val) if val is not None else None

    async def set_state(self, owner_uid: int, state_key: str, value: dict[str, Any]) -> None:
        self._state[(owner_uid, state_key)] = dict(value)


def _row_to_ledger(row: dict[str, Any]) -> LedgerEntry:
    undo = row.get("undo_payload")
    return LedgerEntry(
        id=int(row["id"]),
        owner_uid=int(row["owner_uid"]),
        run_id=str(row["run_id"]),
        occurred_at=_iso(row.get("occurred_at")),
        trigger_type=row["trigger_type"],
        category=row["category"],
        autonomy_level=row["autonomy_level"],
        summary=str(row["summary"]),
        target_ref=str(row.get("target_ref") or ""),
        action_taken=str(row.get("action_taken") or ""),
        undo_payload=dict(undo) if isinstance(undo, dict) else None,
        reported_at=_iso_opt(row.get("reported_at")),
    )


def _row_to_memory(row: dict[str, Any]) -> MemoryItem:
    meta = row.get("meta")
    return MemoryItem(
        id=int(row["id"]),
        owner_uid=int(row["owner_uid"]),
        kind=row["kind"],
        key=str(row["key"]),
        content=str(row["content"]),
        meta=dict(meta) if isinstance(meta, dict) else {},
        confidence=float(row.get("confidence", 1.0)),
        source=row.get("source") or "explicit_admin",
        active=bool(row.get("active", True)),
        expires_at=_iso_opt(row.get("expires_at")),
        updated_at=_iso(row.get("updated_at")),
    )


def _row_to_proposal(row: dict[str, Any]) -> StewardProposal:
    rec = row.get("recommended_op")
    alts = row.get("alternatives")
    return StewardProposal(
        id=str(row["id"]),
        owner_uid=int(row["owner_uid"]),
        run_id=str(row["run_id"]),
        priority=row["priority"],
        category=row["category"],
        title=str(row["title"]),
        rationale=str(row["rationale"]),
        recommended_op=dict(rec) if isinstance(rec, dict) else {},
        alternatives=(
            [dict(a) for a in alts if isinstance(a, dict)] if isinstance(alts, list) else []
        ),
        status=row["status"],
        admin_feedback=str(row.get("admin_feedback") or ""),
        expires_at=_iso(row.get("expires_at")),
        created_at=_iso(row.get("created_at")),
        resolved_at=_iso_opt(row.get("resolved_at")),
    )


class PostgresStewardStore:
    """PostgreSQL `StewardStore` sharing the checkpointer's `AsyncConnectionPool`."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def setup(self) -> None:
        stmts = [s.strip() for s in _PG_STEWARD_SCHEMA.split(";") if s.strip()]
        async with self._pool.connection() as conn:
            for stmt in stmts:
                await conn.execute(stmt)

    async def append_ledger(self, entry: LedgerEntry) -> LedgerEntry:
        sql = """
            INSERT INTO steward_ledger (
                owner_uid, run_id, trigger_type, category, autonomy_level,
                summary, target_ref, action_taken, undo_payload
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            RETURNING *
        """
        undo_json = (
            json.dumps(entry.undo_payload, ensure_ascii=False) if entry.undo_payload else None
        )
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                sql,
                (
                    entry.owner_uid,
                    entry.run_id,
                    entry.trigger_type,
                    entry.category,
                    entry.autonomy_level,
                    entry.summary,
                    entry.target_ref,
                    entry.action_taken,
                    undo_json,
                ),
            )
            row = await cur.fetchone()
        return _row_to_ledger(row) if row else entry

    async def list_ledger(
        self, owner_uid: int, *, days: int = 3, limit: int = 30
    ) -> list[LedgerEntry]:
        sql = """
            SELECT * FROM steward_ledger
            WHERE owner_uid = %s AND occurred_at >= now() - make_interval(days => %s)
            ORDER BY occurred_at DESC, id DESC
            LIMIT %s
        """
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, (owner_uid, max(1, days), max(1, limit)))
            rows = await cur.fetchall()
        return [_row_to_ledger(r) for r in rows]

    async def mark_ledger_reported(self, entry_ids: list[int]) -> None:
        if not entry_ids:
            return
        sql = (
            "UPDATE steward_ledger SET reported_at = now() "
            "WHERE id = ANY(%s) AND reported_at IS NULL"
        )
        async with self._pool.connection() as conn:
            await conn.execute(sql, (entry_ids,))

    async def upsert_memory(self, item: MemoryItem) -> MemoryItem:
        sql = """
            INSERT INTO steward_memory (
                owner_uid, kind, key, content, meta, confidence,
                source, active, expires_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s::timestamptz, now())
            ON CONFLICT (owner_uid, kind, key) DO UPDATE
                SET content = EXCLUDED.content,
                    meta = EXCLUDED.meta,
                    confidence = EXCLUDED.confidence,
                    source = EXCLUDED.source,
                    active = EXCLUDED.active,
                    expires_at = EXCLUDED.expires_at,
                    updated_at = now()
            RETURNING *
        """
        meta_json = json.dumps(item.meta, ensure_ascii=False)
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                sql,
                (
                    item.owner_uid,
                    item.kind,
                    item.key,
                    item.content,
                    meta_json,
                    item.confidence,
                    item.source,
                    item.active,
                    item.expires_at,
                ),
            )
            row = await cur.fetchone()
        return _row_to_memory(row) if row else item

    async def list_memory(
        self,
        owner_uid: int,
        *,
        kind: MemoryKind | None = None,
        active_only: bool = True,
    ) -> list[MemoryItem]:
        clauses = ["owner_uid = %s"]
        params: list[Any] = [owner_uid]
        if kind is not None:
            clauses.append("kind = %s")
            params.append(kind)
        if active_only:
            clauses.append("active = TRUE")
            clauses.append("(expires_at IS NULL OR expires_at > now())")
        sql = f"SELECT * FROM steward_memory WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC"
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, tuple(params))
            rows = await cur.fetchall()
        return [_row_to_memory(r) for r in rows]

    async def list_active_directives(self, *, limit: int = 6) -> list[MemoryItem]:
        sql = """
            SELECT * FROM steward_memory
            WHERE kind = 'directive'
              AND active = TRUE
              AND (expires_at IS NULL OR expires_at > now())
            ORDER BY updated_at DESC
            LIMIT %s
        """
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, (max(1, limit),))
            rows = await cur.fetchall()
        return [_row_to_memory(r) for r in rows]

    async def delete_memory(self, owner_uid: int, *, kind: MemoryKind, key: str) -> bool:
        sql = "DELETE FROM steward_memory WHERE owner_uid = %s AND kind = %s AND key = %s"
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, (owner_uid, kind, key))
            return bool(cur.rowcount and cur.rowcount > 0)

    async def create_proposal(self, proposal: StewardProposal) -> StewardProposal:
        sql = """
            INSERT INTO steward_proposal (
                id, owner_uid, run_id, priority, category, title, rationale,
                recommended_op, alternatives, status, admin_feedback, expires_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s::timestamptz)
            RETURNING *
        """
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                sql,
                (
                    proposal.id,
                    proposal.owner_uid,
                    proposal.run_id,
                    proposal.priority,
                    proposal.category,
                    proposal.title,
                    proposal.rationale,
                    json.dumps(proposal.recommended_op, ensure_ascii=False),
                    json.dumps(proposal.alternatives, ensure_ascii=False),
                    proposal.status,
                    proposal.admin_feedback,
                    proposal.expires_at,
                ),
            )
            row = await cur.fetchone()
        return _row_to_proposal(row) if row else proposal

    async def get_proposal(self, owner_uid: int, proposal_id: str) -> StewardProposal | None:
        sql = "SELECT * FROM steward_proposal WHERE owner_uid = %s AND id = %s"
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, (owner_uid, proposal_id))
            row = await cur.fetchone()
        return _row_to_proposal(row) if row else None

    async def list_proposals(
        self,
        owner_uid: int,
        *,
        status: ProposalStatus | None = "pending",
        limit: int = 20,
    ) -> list[StewardProposal]:
        if status is None:
            sql = (
                "SELECT * FROM steward_proposal WHERE owner_uid = %s "
                "ORDER BY created_at DESC LIMIT %s"
            )
            params: tuple[Any, ...] = (owner_uid, max(1, limit))
        else:
            sql = (
                "SELECT * FROM steward_proposal WHERE owner_uid = %s AND status = %s "
                "ORDER BY created_at DESC LIMIT %s"
            )
            params = (owner_uid, status, max(1, limit))
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, params)
            rows = await cur.fetchall()
        return [_row_to_proposal(r) for r in rows]

    async def resolve_proposal(
        self,
        owner_uid: int,
        proposal_id: str,
        *,
        status: ProposalStatus,
        feedback: str = "",
    ) -> StewardProposal | None:
        sql = """
            UPDATE steward_proposal
            SET status = %s, admin_feedback = %s, resolved_at = now()
            WHERE owner_uid = %s AND id = %s AND status = 'pending'
            RETURNING *
        """
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, (status, feedback.strip(), owner_uid, proposal_id))
            row = await cur.fetchone()
        return _row_to_proposal(row) if row else None

    async def get_state(self, owner_uid: int, state_key: str) -> dict[str, Any] | None:
        sql = "SELECT state_value FROM steward_state WHERE owner_uid = %s AND state_key = %s"
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, (owner_uid, state_key))
            row = await cur.fetchone()
        val = row.get("state_value") if row else None
        return dict(val) if isinstance(val, dict) else None

    async def set_state(self, owner_uid: int, state_key: str, value: dict[str, Any]) -> None:
        sql = """
            INSERT INTO steward_state (owner_uid, state_key, state_value, updated_at)
            VALUES (%s, %s, %s::jsonb, now())
            ON CONFLICT (owner_uid, state_key) DO UPDATE
                SET state_value = EXCLUDED.state_value,
                    updated_at = now()
        """
        async with self._pool.connection() as conn:
            await conn.execute(sql, (owner_uid, state_key, json.dumps(value, ensure_ascii=False)))
