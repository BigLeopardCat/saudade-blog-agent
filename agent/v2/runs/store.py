"""Storage backends for `agent_run`, `agent_run_event`, and `thread_message` (ADR-0041)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any, Protocol

from agent.v2.runs.models import (
    ActiveRunConflictError,
    ActorKind,
    MessagePart,
    RunEventRecord,
    RunRecord,
    RunStatus,
    RunTrigger,
    ThreadMessage,
    utc_now_iso,
)

logger = logging.getLogger(__name__)

_PG_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_run (
    run_id            TEXT PRIMARY KEY,
    thread_id         TEXT NOT NULL,
    owner_uid         INTEGER NOT NULL,
    actor_kind        TEXT NOT NULL DEFAULT 'user',
    trigger           TEXT NOT NULL DEFAULT 'chat',
    status            TEXT NOT NULL DEFAULT 'queued',
    client_turn_id    TEXT,
    parent_run_id     TEXT,
    proposal_id       TEXT,
    proposal_resolved BOOLEAN NOT NULL DEFAULT FALSE,
    error_code        TEXT,
    error_message     TEXT,
    usage             JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at        TIMESTAMPTZ,
    finished_at       TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS agent_run_single_active
    ON agent_run (thread_id)
    WHERE status IN ('queued', 'running');
CREATE UNIQUE INDEX IF NOT EXISTS agent_run_client_turn_uq
    ON agent_run (thread_id, client_turn_id)
    WHERE client_turn_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS agent_run_thread_created_idx
    ON agent_run (thread_id, created_at DESC);

CREATE TABLE IF NOT EXISTS agent_run_event (
    run_id     TEXT NOT NULL REFERENCES agent_run(run_id) ON DELETE CASCADE,
    seq        INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    payload    JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, seq)
);

CREATE TABLE IF NOT EXISTS thread_message (
    message_id TEXT PRIMARY KEY,
    thread_id  TEXT NOT NULL,
    run_id     TEXT,
    role       TEXT NOT NULL,
    parts      JSONB NOT NULL DEFAULT '[]'::jsonb,
    seq        BIGSERIAL NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS thread_message_thread_seq_idx
    ON thread_message (thread_id, seq ASC);
"""


class RunStore(Protocol):
    """Persistence contract for runs, resumable event logs, and display messages."""

    async def setup(self) -> None: ...

    async def create_run(self, run: RunRecord) -> tuple[RunRecord, bool]:
        """Insert a run; return `(existing, False)` on duplicate `(thread_id, client_turn_id)`."""
        ...

    async def get_run(self, run_id: str) -> RunRecord | None: ...

    async def get_active_run(self, thread_id: str) -> RunRecord | None: ...

    async def get_pending_interrupted_run(self, thread_id: str) -> RunRecord | None: ...

    async def update_run(
        self,
        run_id: str,
        *,
        status: RunStatus | None = None,
        proposal_id: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        usage: dict[str, Any] | None = None,
        started_at: str | None = None,
        finished_at: str | None = None,
    ) -> RunRecord | None: ...

    async def claim_proposal(self, run_id: str, proposal_id: str) -> bool:
        """Atomically mark an interrupted run's proposal as resolved; False if stale/claimed."""
        ...

    async def unclaim_proposal(self, run_id: str, proposal_id: str) -> None:
        """Roll back `claim_proposal` if spawning the resume run fails."""
        ...

    async def invalidate_interrupted_proposals(self, thread_id: str) -> int:
        """Cancel any unresolved interrupted proposals on `thread_id` (used on rewind)."""
        ...

    async def append_event(
        self,
        run_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> RunEventRecord: ...

    async def list_events(self, run_id: str, *, after_seq: int = 0) -> list[RunEventRecord]: ...

    async def append_message(self, message: ThreadMessage) -> None: ...

    async def list_messages(
        self,
        thread_id: str,
        *,
        before_message_id: str | None = None,
        limit: int = 50,
    ) -> tuple[list[ThreadMessage], bool]: ...

    async def find_first_message_id_for_turn(
        self, thread_id: str, client_turn_id: str
    ) -> str | None: ...

    async def delete_messages_from(self, thread_id: str, message_id: str) -> list[str]: ...

    async def delete_thread(self, thread_id: str) -> None: ...


class InMemoryRunStore:
    """In-memory `RunStore` used with `MemorySaver` and offline unit tests."""

    def __init__(self) -> None:
        self._runs: dict[str, RunRecord] = {}
        self._turn_index: dict[tuple[str, str], str] = {}
        self._events: dict[str, list[RunEventRecord]] = {}
        self._messages: dict[str, list[ThreadMessage]] = {}

    async def setup(self) -> None:
        return None

    async def create_run(self, run: RunRecord) -> tuple[RunRecord, bool]:
        if run.client_turn_id:
            existing_id = self._turn_index.get((run.thread_id, run.client_turn_id))
            if existing_id and existing_id in self._runs:
                return self._runs[existing_id].model_copy(deep=True), False
        active = await self.get_active_run(run.thread_id)
        if active is not None:
            raise ActiveRunConflictError(run.thread_id, active.run_id)
        stored = run.model_copy(deep=True)
        self._runs[stored.run_id] = stored
        self._events.setdefault(stored.run_id, [])
        if stored.client_turn_id:
            self._turn_index[(stored.thread_id, stored.client_turn_id)] = stored.run_id
        return stored.model_copy(deep=True), True

    async def get_run(self, run_id: str) -> RunRecord | None:
        rec = self._runs.get(run_id)
        return rec.model_copy(deep=True) if rec is not None else None

    async def get_active_run(self, thread_id: str) -> RunRecord | None:
        for rec in self._runs.values():
            if rec.thread_id == thread_id and rec.status.is_active:
                return rec.model_copy(deep=True)
        return None

    async def get_pending_interrupted_run(self, thread_id: str) -> RunRecord | None:
        candidates = [
            rec
            for rec in self._runs.values()
            if rec.thread_id == thread_id
            and rec.status is RunStatus.INTERRUPTED
            and not rec.proposal_resolved
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda r: r.created_at, reverse=True)
        return candidates[0].model_copy(deep=True)

    async def update_run(
        self,
        run_id: str,
        *,
        status: RunStatus | None = None,
        proposal_id: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        usage: dict[str, Any] | None = None,
        started_at: str | None = None,
        finished_at: str | None = None,
    ) -> RunRecord | None:
        rec = self._runs.get(run_id)
        if rec is None:
            return None
        updates: dict[str, Any] = {}
        if status is not None:
            updates["status"] = status
        if proposal_id is not None:
            updates["proposal_id"] = proposal_id
        if error_code is not None:
            updates["error_code"] = error_code
        if error_message is not None:
            updates["error_message"] = error_message
        if usage is not None:
            updates["usage"] = dict(usage)
        if started_at is not None:
            updates["started_at"] = started_at
        if finished_at is not None:
            updates["finished_at"] = finished_at
        updated = rec.model_copy(update=updates)
        self._runs[run_id] = updated
        return updated.model_copy(deep=True)

    async def claim_proposal(self, run_id: str, proposal_id: str) -> bool:
        rec = self._runs.get(run_id)
        if (
            rec is None
            or rec.status is not RunStatus.INTERRUPTED
            or rec.proposal_resolved
            or rec.proposal_id != proposal_id
        ):
            return False
        self._runs[run_id] = rec.model_copy(update={"proposal_resolved": True})
        return True

    async def unclaim_proposal(self, run_id: str, proposal_id: str) -> None:
        rec = self._runs.get(run_id)
        if (
            rec is not None
            and rec.status is RunStatus.INTERRUPTED
            and rec.proposal_resolved
            and rec.proposal_id == proposal_id
        ):
            self._runs[run_id] = rec.model_copy(update={"proposal_resolved": False})

    async def invalidate_interrupted_proposals(self, thread_id: str) -> int:
        count = 0
        now = utc_now_iso()
        for rid, rec in list(self._runs.items()):
            if (
                rec.thread_id == thread_id
                and rec.status is RunStatus.INTERRUPTED
                and not rec.proposal_resolved
            ):
                self._runs[rid] = rec.model_copy(
                    update={
                        "status": RunStatus.CANCELLED,
                        "proposal_resolved": True,
                        "finished_at": now,
                    }
                )
                count += 1
        return count

    async def append_event(
        self,
        run_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> RunEventRecord:
        bucket = self._events.setdefault(run_id, [])
        ev = RunEventRecord(
            run_id=run_id,
            seq=len(bucket) + 1,
            event_type=event_type,
            payload=dict(payload),
            created_at=utc_now_iso(),
        )
        bucket.append(ev)
        return ev.model_copy(deep=True)

    async def list_events(self, run_id: str, *, after_seq: int = 0) -> list[RunEventRecord]:
        bucket = self._events.get(run_id, [])
        return [ev.model_copy(deep=True) for ev in bucket if ev.seq > after_seq]

    async def append_message(self, message: ThreadMessage) -> None:
        bucket = self._messages.setdefault(message.thread_id, [])
        bucket.append(message.model_copy(deep=True))

    async def list_messages(
        self,
        thread_id: str,
        *,
        before_message_id: str | None = None,
        limit: int = 50,
    ) -> tuple[list[ThreadMessage], bool]:
        bucket = self._messages.get(thread_id, [])
        end = len(bucket)
        if before_message_id:
            for idx, msg in enumerate(bucket):
                if msg.message_id == before_message_id:
                    end = idx
                    break
        start = max(0, end - max(1, limit))
        out: list[ThreadMessage] = []
        for m in bucket[start:end]:
            copied = m.model_copy(deep=True)
            if copied.client_turn_id is None and copied.run_id:
                run = self._runs.get(copied.run_id)
                if run is not None and run.client_turn_id:
                    copied.client_turn_id = run.client_turn_id
            out.append(copied)
        return out, start > 0

    async def find_first_message_id_for_turn(
        self, thread_id: str, client_turn_id: str
    ) -> str | None:
        run_id = self._turn_index.get((thread_id, client_turn_id))
        for msg in self._messages.get(thread_id, []):
            if (run_id and msg.run_id == run_id) or msg.client_turn_id == client_turn_id:
                return msg.message_id
        return None

    async def delete_messages_from(self, thread_id: str, message_id: str) -> list[str]:
        bucket = self._messages.get(thread_id, [])
        for idx, msg in enumerate(bucket):
            if msg.message_id == message_id:
                removed = [m.message_id for m in bucket[idx:]]
                self._messages[thread_id] = bucket[:idx]
                return removed
        return []

    async def delete_thread(self, thread_id: str) -> None:
        self._messages.pop(thread_id, None)
        run_ids = [rid for rid, r in self._runs.items() if r.thread_id == thread_id]
        for rid in run_ids:
            rec = self._runs.pop(rid, None)
            if rec is not None and rec.client_turn_id:
                self._turn_index.pop((thread_id, rec.client_turn_id), None)
            self._events.pop(rid, None)


def _iso_or_none(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.astimezone(UTC).isoformat(timespec="milliseconds")
    return str(val)


def _row_to_run(row: dict[str, Any]) -> RunRecord:
    usage = row.get("usage")
    return RunRecord(
        run_id=str(row["run_id"]),
        thread_id=str(row["thread_id"]),
        owner_uid=int(row["owner_uid"]),
        actor_kind=ActorKind(str(row["actor_kind"])),
        trigger=RunTrigger(str(row["trigger"])),
        status=RunStatus(str(row["status"])),
        client_turn_id=row.get("client_turn_id"),
        parent_run_id=row.get("parent_run_id"),
        proposal_id=row.get("proposal_id"),
        proposal_resolved=bool(row.get("proposal_resolved", False)),
        error_code=row.get("error_code"),
        error_message=row.get("error_message"),
        usage=dict(usage) if isinstance(usage, dict) else {},
        created_at=_iso_or_none(row.get("created_at")) or utc_now_iso(),
        started_at=_iso_or_none(row.get("started_at")),
        finished_at=_iso_or_none(row.get("finished_at")),
    )


def _row_to_message(row: dict[str, Any]) -> ThreadMessage:
    raw_parts = row.get("parts") or []
    parts = [MessagePart.model_validate(p) for p in raw_parts if isinstance(p, dict)]
    return ThreadMessage(
        message_id=str(row["message_id"]),
        thread_id=str(row["thread_id"]),
        run_id=row.get("run_id"),
        client_turn_id=row.get("client_turn_id"),
        role=row["role"],
        parts=parts,
        created_at=_iso_or_none(row.get("created_at")) or utc_now_iso(),
    )


class PostgresRunStore:
    """PostgreSQL `RunStore` sharing the checkpointer's `AsyncConnectionPool`."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool
        self._run_seqs: dict[str, int] = {}
        self._run_seq_locks: dict[str, asyncio.Lock] = {}

    def _evict_run_seq(self, run_id: str) -> None:
        self._run_seqs.pop(run_id, None)
        self._run_seq_locks.pop(run_id, None)

    def _seq_lock(self, run_id: str) -> asyncio.Lock:
        lock = self._run_seq_locks.get(run_id)
        if lock is None:
            if len(self._run_seq_locks) >= 512:
                self._run_seq_locks.clear()
                self._run_seqs.clear()
            lock = asyncio.Lock()
            self._run_seq_locks[run_id] = lock
        return lock

    async def setup(self) -> None:
        statements = [stmt.strip() for stmt in _PG_SCHEMA_SQL.split(";") if stmt.strip()]
        async with self._pool.connection() as conn:
            for stmt in statements:
                await conn.execute(stmt)
            # Clear orphaned active runs left behind by a crashed or restarted worker so
            # the partial unique index `agent_run_single_active` never locks out a thread.
            await conn.execute(
                """
                UPDATE agent_run
                SET status = 'failed',
                    error_code = 'worker_restarted',
                    error_message = '服务重启中断了上一轮任务，请重试。',
                    finished_at = NOW()
                WHERE status IN ('queued', 'running')
                """
            )

    async def _find_by_turn(self, thread_id: str, client_turn_id: str) -> RunRecord | None:
        sql = "SELECT * FROM agent_run WHERE thread_id = %s AND client_turn_id = %s"
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, (thread_id, client_turn_id))
            row = await cur.fetchone()
        return _row_to_run(row) if row else None

    async def create_run(self, run: RunRecord) -> tuple[RunRecord, bool]:
        from psycopg.errors import UniqueViolation

        if run.client_turn_id:
            existing = await self._find_by_turn(run.thread_id, run.client_turn_id)
            if existing is not None:
                return existing, False
        sql = """
            INSERT INTO agent_run (
                run_id, thread_id, owner_uid, actor_kind, trigger, status,
                client_turn_id, parent_run_id, proposal_id, usage
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            RETURNING *
        """
        params = (
            run.run_id,
            run.thread_id,
            run.owner_uid,
            run.actor_kind.value,
            run.trigger.value,
            run.status.value,
            run.client_turn_id,
            run.parent_run_id,
            run.proposal_id,
            json.dumps(run.usage, ensure_ascii=False),
        )
        try:
            async with self._pool.connection() as conn:
                cur = await conn.execute(sql, params)
                row = await cur.fetchone()
            return _row_to_run(row), True
        except UniqueViolation as exc:
            constraint = getattr(getattr(exc, "diag", None), "constraint_name", "") or ""
            if run.client_turn_id and "client_turn" in constraint:
                existing = await self._find_by_turn(run.thread_id, run.client_turn_id)
                if existing is not None:
                    return existing, False
            active = await self.get_active_run(run.thread_id)
            raise ActiveRunConflictError(
                run.thread_id, active.run_id if active else ""
            ) from None

    async def get_run(self, run_id: str) -> RunRecord | None:
        async with self._pool.connection() as conn:
            cur = await conn.execute("SELECT * FROM agent_run WHERE run_id = %s", (run_id,))
            row = await cur.fetchone()
        return _row_to_run(row) if row else None

    async def get_active_run(self, thread_id: str) -> RunRecord | None:
        sql = """
            SELECT * FROM agent_run
            WHERE thread_id = %s AND status IN ('queued', 'running')
            ORDER BY created_at DESC LIMIT 1
        """
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, (thread_id,))
            row = await cur.fetchone()
        return _row_to_run(row) if row else None

    async def get_pending_interrupted_run(self, thread_id: str) -> RunRecord | None:
        sql = """
            SELECT * FROM agent_run
            WHERE thread_id = %s AND status = 'interrupted' AND proposal_resolved = FALSE
            ORDER BY created_at DESC LIMIT 1
        """
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, (thread_id,))
            row = await cur.fetchone()
        return _row_to_run(row) if row else None

    async def update_run(
        self,
        run_id: str,
        *,
        status: RunStatus | None = None,
        proposal_id: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        usage: dict[str, Any] | None = None,
        started_at: str | None = None,
        finished_at: str | None = None,
    ) -> RunRecord | None:
        sets: list[str] = []
        vals: list[Any] = []
        if status is not None:
            sets.append("status = %s")
            vals.append(status.value)
        if proposal_id is not None:
            sets.append("proposal_id = %s")
            vals.append(proposal_id)
        if error_code is not None:
            sets.append("error_code = %s")
            vals.append(error_code)
        if error_message is not None:
            sets.append("error_message = %s")
            vals.append(error_message)
        if usage is not None:
            sets.append("usage = %s::jsonb")
            vals.append(json.dumps(usage, ensure_ascii=False))
        if started_at is not None:
            sets.append("started_at = %s::timestamptz")
            vals.append(started_at)
        if finished_at is not None:
            sets.append("finished_at = %s::timestamptz")
            vals.append(finished_at)
        if not sets:
            return await self.get_run(run_id)
        vals.append(run_id)
        sql = f"UPDATE agent_run SET {', '.join(sets)} WHERE run_id = %s RETURNING *"
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, tuple(vals))
            row = await cur.fetchone()
        if status is not None and status.is_terminal:
            self._evict_run_seq(run_id)
        return _row_to_run(row) if row else None

    async def claim_proposal(self, run_id: str, proposal_id: str) -> bool:
        sql = """
            UPDATE agent_run
            SET proposal_resolved = TRUE
            WHERE run_id = %s
              AND status = 'interrupted'
              AND proposal_resolved = FALSE
              AND proposal_id = %s
            RETURNING run_id
        """
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, (run_id, proposal_id))
            row = await cur.fetchone()
        return row is not None

    async def unclaim_proposal(self, run_id: str, proposal_id: str) -> None:
        sql = """
            UPDATE agent_run
            SET proposal_resolved = FALSE
            WHERE run_id = %s
              AND status = 'interrupted'
              AND proposal_resolved = TRUE
              AND proposal_id = %s
        """
        async with self._pool.connection() as conn:
            await conn.execute(sql, (run_id, proposal_id))

    async def invalidate_interrupted_proposals(self, thread_id: str) -> int:
        sql = """
            UPDATE agent_run
            SET status = 'cancelled',
                proposal_resolved = TRUE,
                finished_at = NOW()
            WHERE thread_id = %s
              AND status = 'interrupted'
              AND proposal_resolved = FALSE
        """
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, (thread_id,))
            return int(cur.rowcount or 0)

    async def _append_event_locked_fallback(
        self,
        run_id: str,
        event_type: str,
        payload_json: str,
    ) -> dict[str, Any]:
        lock_sql = "SELECT 1 FROM agent_run WHERE run_id = %s FOR UPDATE"
        sql = """
            INSERT INTO agent_run_event (run_id, seq, event_type, payload)
            VALUES (
                %s,
                COALESCE((SELECT MAX(seq) FROM agent_run_event WHERE run_id = %s), 0) + 1,
                %s,
                %s::jsonb
            )
            RETURNING run_id, seq, event_type, payload, created_at
        """
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(lock_sql, (run_id,))
            cur = await conn.execute(sql, (run_id, run_id, event_type, payload_json))
            row: dict[str, Any] = await cur.fetchone()
        return row

    async def append_event(
        self,
        run_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> RunEventRecord:
        from psycopg.errors import UniqueViolation

        payload_json = json.dumps(payload, ensure_ascii=False)
        async with self._seq_lock(run_id):
            if run_id not in self._run_seqs:
                async with self._pool.connection() as conn:
                    cur = await conn.execute(
                        "SELECT COALESCE(MAX(seq), 0) AS s FROM agent_run_event WHERE run_id = %s",
                        (run_id,),
                    )
                    max_row = await cur.fetchone()
                self._run_seqs[run_id] = int(max_row["s"]) if max_row else 0

            next_seq = self._run_seqs[run_id] + 1
            insert_sql = """
                INSERT INTO agent_run_event (run_id, seq, event_type, payload)
                VALUES (%s, %s, %s, %s::jsonb)
                RETURNING run_id, seq, event_type, payload, created_at
            """
            try:
                async with self._pool.connection() as conn:
                    cur = await conn.execute(
                        insert_sql, (run_id, next_seq, event_type, payload_json)
                    )
                    row = await cur.fetchone()
                self._run_seqs[run_id] = int(row["seq"])
            except UniqueViolation:
                row = await self._append_event_locked_fallback(run_id, event_type, payload_json)
                self._run_seqs[run_id] = int(row["seq"])

        return RunEventRecord(
            run_id=str(row["run_id"]),
            seq=int(row["seq"]),
            event_type=str(row["event_type"]),
            payload=dict(row["payload"]) if isinstance(row.get("payload"), dict) else {},
            created_at=_iso_or_none(row.get("created_at")) or utc_now_iso(),
        )

    async def list_events(self, run_id: str, *, after_seq: int = 0) -> list[RunEventRecord]:
        sql = """
            SELECT run_id, seq, event_type, payload, created_at
            FROM agent_run_event
            WHERE run_id = %s AND seq > %s
            ORDER BY seq ASC
        """
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, (run_id, after_seq))
            rows = await cur.fetchall()
        return [
            RunEventRecord(
                run_id=str(r["run_id"]),
                seq=int(r["seq"]),
                event_type=str(r["event_type"]),
                payload=dict(r["payload"]) if isinstance(r.get("payload"), dict) else {},
                created_at=_iso_or_none(r.get("created_at")) or utc_now_iso(),
            )
            for r in rows
        ]

    async def append_message(self, message: ThreadMessage) -> None:
        sql = """
            INSERT INTO thread_message (message_id, thread_id, run_id, role, parts)
            VALUES (%s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (message_id) DO NOTHING
        """
        parts_json = json.dumps(
            [p.model_dump(exclude_none=True) for p in message.parts],
            ensure_ascii=False,
        )
        async with self._pool.connection() as conn:
            await conn.execute(
                sql,
                (message.message_id, message.thread_id, message.run_id, message.role, parts_json),
            )

    async def list_messages(
        self,
        thread_id: str,
        *,
        before_message_id: str | None = None,
        limit: int = 50,
    ) -> tuple[list[ThreadMessage], bool]:
        fetch_limit = max(1, limit) + 1
        async with self._pool.connection() as conn:
            if before_message_id:
                sql = """
                    SELECT m.*, r.client_turn_id
                    FROM thread_message m
                    LEFT JOIN agent_run r ON r.run_id = m.run_id
                    WHERE m.thread_id = %s
                      AND m.seq < COALESCE(
                          (SELECT seq FROM thread_message
                           WHERE thread_id = %s AND message_id = %s),
                          9223372036854775807
                      )
                    ORDER BY m.seq DESC LIMIT %s
                """
                cur = await conn.execute(
                    sql, (thread_id, thread_id, before_message_id, fetch_limit)
                )
            else:
                sql = """
                    SELECT m.*, r.client_turn_id
                    FROM thread_message m
                    LEFT JOIN agent_run r ON r.run_id = m.run_id
                    WHERE m.thread_id = %s
                    ORDER BY m.seq DESC LIMIT %s
                """
                cur = await conn.execute(sql, (thread_id, fetch_limit))
            rows = await cur.fetchall()
        has_more = len(rows) > limit
        sliced = list(reversed(rows[:limit]))
        return [_row_to_message(r) for r in sliced], has_more

    async def find_first_message_id_for_turn(
        self, thread_id: str, client_turn_id: str
    ) -> str | None:
        sql = """
            SELECT m.message_id
            FROM thread_message m
            JOIN agent_run r ON r.run_id = m.run_id
            WHERE m.thread_id = %s
              AND r.thread_id = %s
              AND r.client_turn_id = %s
            ORDER BY m.seq ASC
            LIMIT 1
        """
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, (thread_id, thread_id, client_turn_id))
            row = await cur.fetchone()
        return str(row["message_id"]) if row else None

    async def delete_messages_from(self, thread_id: str, message_id: str) -> list[str]:
        sql = """
            DELETE FROM thread_message
            WHERE thread_id = %s
              AND seq >= (
                  SELECT seq FROM thread_message
                  WHERE thread_id = %s AND message_id = %s
              )
            RETURNING message_id
        """
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, (thread_id, thread_id, message_id))
            rows = await cur.fetchall()
        return [str(r["message_id"]) for r in rows]

    async def delete_thread(self, thread_id: str) -> None:
        async with self._pool.connection() as conn:
            await conn.execute("DELETE FROM thread_message WHERE thread_id = %s", (thread_id,))
            await conn.execute("DELETE FROM agent_run WHERE thread_id = %s", (thread_id,))
