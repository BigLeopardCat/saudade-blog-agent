#!/usr/bin/env python3
"""Bounded PostgreSQL retention & active-thread compaction for LangGraph v2 checkpoints.

Dry-run by default:
1. Identifies expired threads whose latest checkpoint timestamp is older than `keep_days`
   (default 30) and deletes them atomically on `--apply`.
2. Compacts active long-running threads exceeding `keep_checkpoints_per_thread` (default 16),
   retaining the newest N checkpoints per `(thread_id, checkpoint_ns)` while pruning older
   superseded `checkpoints`, `checkpoint_writes`, and unreferenced `checkpoint_blobs`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

DEFAULT_KEEP_DAYS = 30
DEFAULT_MAX_THREADS = 200
DEFAULT_KEEP_CHECKPOINTS_PER_THREAD = 16
_TS_REGEX = r"^\d{4}-\d{2}-\d{2}T"
_CHECKPOINT_TABLES = ("checkpoint_writes", "checkpoint_blobs", "checkpoints")

_PLAN_SQL = """
SELECT
    thread_id,
    count(*) AS checkpoint_rows,
    max(
        CASE WHEN checkpoint->>'ts' ~ %s
             THEN (checkpoint->>'ts')::timestamptz
        END
    ) AS last_at,
    count(*) FILTER (
        WHERE checkpoint->>'ts' IS NULL OR NOT (checkpoint->>'ts' ~ %s)
    ) AS undated
FROM checkpoints
GROUP BY thread_id
ORDER BY last_at ASC NULLS LAST, thread_id ASC
"""

_FRESHNESS_SQL = """
SELECT EXISTS (
    SELECT 1
    FROM checkpoints
    WHERE thread_id = %s
      AND (
          checkpoint->>'ts' IS NULL
          OR NOT (checkpoint->>'ts' ~ %s)
          OR (checkpoint->>'ts')::timestamptz >= %s
      )
)
"""

_COMPACT_CANDIDATES_SQL = """
SELECT thread_id, checkpoint_ns, count(*) AS cnt
FROM checkpoints
GROUP BY thread_id, checkpoint_ns
HAVING count(*) > %s
ORDER BY cnt DESC, thread_id ASC
"""


@dataclass(frozen=True)
class ThreadCandidate:
    thread_id: str
    checkpoint_rows: int
    last_at: str


@dataclass(frozen=True)
class RetentionPlan:
    cutoff_iso: str
    keep_days: int
    total_threads: int
    candidates: list[ThreadCandidate]
    deferred_count: int
    undated_threads: int


def build_plan_from_rows(
    rows: Sequence[tuple[str, int, datetime | None, int]],
    *,
    cutoff: datetime,
    keep_days: int = DEFAULT_KEEP_DAYS,
    max_threads: int = DEFAULT_MAX_THREADS,
) -> RetentionPlan:
    """Classify grouped checkpoint rows into expired candidates vs kept/undated."""
    if keep_days < 1:
        raise ValueError("--keep-days must be >= 1")
    expired: list[ThreadCandidate] = []
    undated_threads = 0
    for thread_id, count_rows, last_at, undated in rows:
        if undated > 0 or last_at is None:
            undated_threads += 1
            continue
        ts_utc = last_at.astimezone(UTC) if last_at.tzinfo else last_at.replace(tzinfo=UTC)
        if ts_utc < cutoff:
            expired.append(
                ThreadCandidate(
                    thread_id=thread_id,
                    checkpoint_rows=int(count_rows),
                    last_at=ts_utc.isoformat(timespec="seconds"),
                )
            )
    limit = max(0, max_threads)
    return RetentionPlan(
        cutoff_iso=cutoff.isoformat(timespec="seconds"),
        keep_days=keep_days,
        total_threads=len(rows),
        candidates=expired[:limit],
        deferred_count=max(0, len(expired) - limit),
        undated_threads=undated_threads,
    )


def _table_exists(conn: Any, table_name: str) -> bool:
    row = conn.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{table_name}",)).fetchone()
    return bool(row and row[0])


def _delete_expired_thread(
    conn: Any,
    thread_id: str,
    cutoff: datetime,
    existing_tables: Sequence[str],
) -> dict[str, int] | None:
    """Delete one expired thread inside a transaction after re-verifying staleness."""
    with conn.transaction():
        fresh_row = conn.execute(_FRESHNESS_SQL, (thread_id, _TS_REGEX, cutoff)).fetchone()
        if fresh_row and fresh_row[0]:
            return None
        deleted: dict[str, int] = {}
        for table in existing_tables:
            cur = conn.execute(f"DELETE FROM {table} WHERE thread_id = %s", (thread_id,))
            deleted[table] = int(cur.rowcount or 0)
        return deleted


def _active_run_threads(conn: Any) -> set[str]:
    if not _table_exists(conn, "agent_run"):
        return set()
    rows = conn.execute(
        "SELECT DISTINCT thread_id FROM agent_run WHERE status IN ('queued', 'running')"
    ).fetchall()
    return {str(r[0]) for r in rows if r and r[0]}


def _compact_one_thread_ns(
    conn: Any,
    thread_id: str,
    checkpoint_ns: str,
    keep_per_thread: int,
    *,
    has_writes: bool,
    has_blobs: bool,
) -> tuple[int, int, int]:
    """Prune superseded checkpoints & unreferenced blobs for one `(thread_id, ns)`."""
    with conn.transaction():
        del_ckpts = conn.execute(
            """
            WITH kept AS (
                SELECT checkpoint_id
                FROM checkpoints
                WHERE thread_id = %s AND checkpoint_ns = %s
                ORDER BY checkpoint_id DESC
                LIMIT %s
            )
            DELETE FROM checkpoints
            WHERE thread_id = %s
              AND checkpoint_ns = %s
              AND checkpoint_id NOT IN (SELECT checkpoint_id FROM kept)
            """,
            (thread_id, checkpoint_ns, keep_per_thread, thread_id, checkpoint_ns),
        )
        n_ckpts = int(del_ckpts.rowcount or 0)
        n_writes = 0
        if has_writes and n_ckpts > 0:
            del_w = conn.execute(
                """
                DELETE FROM checkpoint_writes w
                WHERE w.thread_id = %s
                  AND w.checkpoint_ns = %s
                  AND NOT EXISTS (
                      SELECT 1 FROM checkpoints c
                      WHERE c.thread_id = w.thread_id
                        AND c.checkpoint_ns = w.checkpoint_ns
                        AND c.checkpoint_id = w.checkpoint_id
                  )
                """,
                (thread_id, checkpoint_ns),
            )
            n_writes = int(del_w.rowcount or 0)
        n_blobs = 0
        if has_blobs and n_ckpts > 0:
            del_b = conn.execute(
                """
                DELETE FROM checkpoint_blobs b
                WHERE b.thread_id = %s
                  AND b.checkpoint_ns = %s
                  AND NOT EXISTS (
                      SELECT 1
                      FROM checkpoints c,
                           LATERAL jsonb_each_text(
                               COALESCE(c.checkpoint->'channel_versions', '{}'::jsonb)
                           ) AS kv(k, v)
                      WHERE c.thread_id = b.thread_id
                        AND c.checkpoint_ns = b.checkpoint_ns
                        AND kv.k = b.channel
                        AND kv.v = b.version
                  )
                """,
                (thread_id, checkpoint_ns),
            )
            n_blobs = int(del_b.rowcount or 0)
    return n_ckpts, n_writes, n_blobs


def compact_active_threads(
    conn: Any,
    *,
    keep_per_thread: int = DEFAULT_KEEP_CHECKPOINTS_PER_THREAD,
    apply: bool = False,
) -> dict[str, Any]:
    """Plan or apply active-thread checkpoint history compaction safely."""
    if keep_per_thread <= 0:
        return {"enabled": False, "candidates": 0, "prunable_checkpoints": 0}
    busy_threads = _active_run_threads(conn)
    raw = conn.execute(_COMPACT_CANDIDATES_SQL, (keep_per_thread,)).fetchall()
    eligible = [
        (str(tid), str(ns or ""), int(cnt))
        for tid, ns, cnt in raw
        if str(tid) not in busy_threads
    ]
    prunable = sum(max(0, cnt - keep_per_thread) for _, _, cnt in eligible)
    summary: dict[str, Any] = {
        "enabled": True,
        "keep_per_thread": keep_per_thread,
        "candidates": len(eligible),
        "skipped_busy": len(raw) - len(eligible),
        "prunable_checkpoints": prunable,
    }
    if not apply or not eligible:
        return summary

    has_writes = _table_exists(conn, "checkpoint_writes")
    has_blobs = _table_exists(conn, "checkpoint_blobs")
    deleted_ckpts = 0
    deleted_writes = 0
    deleted_blobs = 0
    compacted = 0
    for tid, ns, _cnt in eligible:
        nc, nw, nb = _compact_one_thread_ns(
            conn,
            tid,
            ns,
            keep_per_thread,
            has_writes=has_writes,
            has_blobs=has_blobs,
        )
        if nc > 0:
            compacted += 1
        deleted_ckpts += nc
        deleted_writes += nw
        deleted_blobs += nb

    summary["applied"] = {
        "compacted_threads": compacted,
        "deleted_checkpoints": deleted_ckpts,
        "deleted_writes": deleted_writes,
        "deleted_blobs": deleted_blobs,
    }
    return summary


def _prune_auxiliary_tables(conn: Any, cutoff: datetime) -> dict[str, int]:
    """Prune expired upload tickets, revoked OAuth JTIs, and old terminal agent runs."""
    pruned: dict[str, int] = {}
    if _table_exists(conn, "mcp_upload_tickets"):
        cur = conn.execute("DELETE FROM mcp_upload_tickets WHERE expires_at <= now()")
        pruned["mcp_upload_tickets"] = int(cur.rowcount or 0)
    if _table_exists(conn, "mcp_oauth_revoked_jti"):
        cur = conn.execute("DELETE FROM mcp_oauth_revoked_jti WHERE expires_at <= now()")
        pruned["mcp_oauth_revoked_jti"] = int(cur.rowcount or 0)
    if _table_exists(conn, "agent_run"):
        cur = conn.execute(
            """
            DELETE FROM agent_run
            WHERE status IN ('succeeded', 'failed', 'cancelled')
              AND finished_at IS NOT NULL
              AND finished_at < %s
            """,
            (cutoff,),
        )
        pruned["agent_run"] = int(cur.rowcount or 0)
    return pruned


def run_retention(
    *,
    dsn: str,
    keep_days: int = DEFAULT_KEEP_DAYS,
    max_threads: int = DEFAULT_MAX_THREADS,
    keep_checkpoints_per_thread: int = DEFAULT_KEEP_CHECKPOINTS_PER_THREAD,
    apply: bool = False,
    now: datetime | None = None,
) -> tuple[dict[str, Any], int]:
    """Plan and optionally apply PostgreSQL checkpoint retention and active compaction."""
    clean_dsn = dsn.strip()
    if not clean_dsn:
        return {"status": "skipped", "reason": "CHECKPOINT_DSN not configured"}, 0

    import psycopg

    anchor = (now or datetime.now(UTC)).astimezone(UTC)
    cutoff = anchor - timedelta(days=keep_days)

    with psycopg.connect(clean_dsn, connect_timeout=10) as conn:
        if not _table_exists(conn, "checkpoints"):
            return {"status": "skipped", "reason": "checkpoints table does not exist"}, 0
        raw_rows = conn.execute(_PLAN_SQL, (_TS_REGEX, _TS_REGEX)).fetchall()
        plan = build_plan_from_rows(
            raw_rows,
            cutoff=cutoff,
            keep_days=keep_days,
            max_threads=max_threads,
        )
        existing_tables = [t for t in _CHECKPOINT_TABLES if _table_exists(conn, t)]

        deleted_threads = 0
        skipped_fresh = 0
        deleted_rows: dict[str, int] = {t: 0 for t in existing_tables}
        auxiliary_pruned: dict[str, int] = {}
        errors: list[str] = []

        if apply:
            for item in plan.candidates:
                try:
                    counts = _delete_expired_thread(conn, item.thread_id, cutoff, existing_tables)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{item.thread_id}: {exc}")
                    continue
                if counts is None:
                    skipped_fresh += 1
                    continue
                deleted_threads += 1
                for table, num in counts.items():
                    deleted_rows[table] += num
            try:
                with conn.transaction():
                    auxiliary_pruned = _prune_auxiliary_tables(conn, cutoff)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"auxiliary_prune: {exc}")

        try:
            compaction = compact_active_threads(
                conn,
                keep_per_thread=keep_checkpoints_per_thread,
                apply=apply,
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"compaction: {exc}")
            compaction = {"enabled": True, "error": str(exc)}

    payload: dict[str, Any] = {
        "status": "error" if errors else "ok",
        "mode": "apply" if apply else "dry-run",
        "cutoff_utc": plan.cutoff_iso,
        "keep_days": plan.keep_days,
        "total_threads": plan.total_threads,
        "expired_candidates": len(plan.candidates),
        "deferred_count": plan.deferred_count,
        "undated_threads": plan.undated_threads,
        "candidates": [asdict(c) for c in plan.candidates[:20]],
        "compaction": compaction,
        "applied": (
            {
                "deleted_threads": deleted_threads,
                "skipped_fresh": skipped_fresh,
                "deleted_rows": deleted_rows,
                "auxiliary_pruned": auxiliary_pruned,
            }
            if apply
            else None
        ),
        "errors": errors,
    }
    return payload, (1 if errors else 0)


def _format_human(payload: dict[str, Any]) -> str:
    if payload.get("status") == "skipped":
        return f"PG Checkpoint Retention: skipped ({payload.get('reason')})\n"
    lines = [
        (
            f"PG Checkpoint Retention ({payload['mode']}, cutoff<{payload['cutoff_utc']}, "
            f"keep={payload['keep_days']}d): total_threads={payload['total_threads']} "
            f"expired={payload['expired_candidates']} deferred={payload['deferred_count']} "
            f"undated={payload['undated_threads']}"
        )
    ]
    comp = payload.get("compaction")
    if isinstance(comp, dict) and comp.get("enabled"):
        lines.append(
            f"Compaction: candidates={comp.get('candidates', 0)} "
            f"prunable={comp.get('prunable_checkpoints', 0)} "
            f"applied={comp.get('applied')}"
        )
    applied = payload.get("applied")
    if isinstance(applied, dict):
        lines.append(
            f"Applied: deleted_threads={applied['deleted_threads']} "
            f"skipped_fresh={applied['skipped_fresh']} deleted_rows={applied['deleted_rows']}"
        )
    if payload.get("errors"):
        lines.append(f"Errors: {payload['errors']}")
    return "\n".join(lines) + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Prune expired LangGraph v2 checkpoints and compact active threads."
    )
    parser.add_argument(
        "--dsn",
        default=os.getenv("CHECKPOINT_DSN", ""),
        help="PostgreSQL DSN (defaults to CHECKPOINT_DSN env var)",
    )
    parser.add_argument(
        "--keep-days",
        type=int,
        default=DEFAULT_KEEP_DAYS,
        help="Retain threads active within the last N days (default: 30)",
    )
    parser.add_argument(
        "--max-threads",
        type=int,
        default=DEFAULT_MAX_THREADS,
        help="Maximum expired threads to delete per run (default: 200)",
    )
    parser.add_argument(
        "--keep-checkpoints-per-thread",
        type=int,
        default=DEFAULT_KEEP_CHECKPOINTS_PER_THREAD,
        help="Keep latest N checkpoints per active thread/ns (0 disables; default: 16)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Delete expired threads and compact active threads (omit for dry-run)",
    )
    parser.add_argument("--json", action="store_true", help="Output JSON summary")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    payload, rc = run_retention(
        dsn=args.dsn,
        keep_days=args.keep_days,
        max_threads=args.max_threads,
        keep_checkpoints_per_thread=args.keep_checkpoints_per_thread,
        apply=args.apply,
    )
    if args.json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    else:
        sys.stdout.write(_format_human(payload))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
