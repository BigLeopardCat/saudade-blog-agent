#!/usr/bin/env python3
"""Cross-repo end-to-end contract drill: Rust `/api/v1/*` <-> Agent Runs API <-> PostgreSQL.

Uses a deterministic local synthetic OpenAI-compatible SSE provider (zero external
LLM calls or credentials) while running the real compiled `saudade_blog_bin`, real
`saudade-blog-agent` (`uvicorn agent.main:app`), and isolated PostgreSQL databases.

Verified contracts:
  1. `/api/v1/chat/runs`: JWT auth, Tier 0 tool round-trip, resumable SSE framing,
     `chat_history` settlement persistence, and JSONL trace telemetry (`input_tokens`,
     `cache_read_tokens`).
  2. `/api/v1/chat/runs/{run_id}/resume`: Tier 2 `interrupt()` pause (zero pre-approval
     DB mutation), `approve` resume via `AsyncPostgresSaver` + `proposal_id`, and
     `reject` cancellation.
  3. `/api/v1/admin/{diagnostics,reports}`: admin 200 envelope & regular-user 403 RBAC.
  4. `Idempotency-Key`: exact replay (`meta.idempotent_replay=true`) & 409 payload conflict.
  5. Concurrency backpressure (`AGENT_MAX_CONCURRENT=1`): Rust forwards 429 on slot
     exhaustion and `/health` confirms `chat_slots_in_use == 0` after release.
  6. `/internal/v1/rag/events`: timestamped HMAC-SHA256 verification (401 invalid, 200 valid).
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
import jwt
import psycopg
from psycopg import sql

AGENT_ROOT = Path(__file__).resolve().parents[2]
RUST_PORT = 18081
AGENT_PORT = 18082


class SyntheticProvider(ThreadingHTTPServer):
    """Deterministic OpenAI-compatible streaming server for v2 contract drills."""

    daemon_threads = True

    def __init__(self, *, draft_article_id: int) -> None:
        super().__init__(("127.0.0.1", 0), _ProviderHandler)
        self.draft_article_id = draft_article_id
        self.lock = threading.Lock()
        self.calls: list[str] = []
        self.hold_entered = threading.Event()
        self.hold_release = threading.Event()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {"calls": list(self.calls)}


def _sse_chunk(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


class _ProviderHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: SyntheticProvider

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send_stream_chunks(self, frames: list[bytes]) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        for frame in frames:
            self.wfile.write(frame)
            self.wfile.flush()

    def _usage_frame(self, prompt_tokens: int = 1200, cached_tokens: int = 800) -> bytes:
        return _sse_chunk(
            {
                "id": "chatcmpl-v2-ci",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": "gpt-4o-mini",
                "choices": [],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": 32,
                    "total_tokens": prompt_tokens + 32,
                    "prompt_tokens_details": {"cached_tokens": cached_tokens},
                },
            }
        )

    def _text_frames(self, text: str) -> list[bytes]:
        return [
            _sse_chunk(
                {
                    "id": "chatcmpl-v2-ci",
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": "gpt-4o-mini",
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}}],
                }
            ),
            _sse_chunk(
                {
                    "id": "chatcmpl-v2-ci",
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": "gpt-4o-mini",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
            ),
            self._usage_frame(),
            b"data: [DONE]\n\n",
        ]

    def _tool_call_frames(self, call_id: str, name: str, arguments: dict[str, Any]) -> list[bytes]:
        args_json = json.dumps(arguments, ensure_ascii=False)
        return [
            _sse_chunk(
                {
                    "id": "chatcmpl-v2-ci",
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": "gpt-4o-mini",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": call_id,
                                        "type": "function",
                                        "function": {"name": name, "arguments": args_json},
                                    }
                                ],
                            },
                        }
                    ],
                }
            ),
            _sse_chunk(
                {
                    "id": "chatcmpl-v2-ci",
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": "gpt-4o-mini",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                }
            ),
            self._usage_frame(prompt_tokens=1500, cached_tokens=900),
            b"data: [DONE]\n\n",
        ]

    def _handle_hold_slot(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        first = _sse_chunk(
            {
                "id": "chatcmpl-v2-ci",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": "gpt-4o-mini",
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": "HOLD_START"}}],
            }
        )
        self.wfile.write(first)
        self.wfile.flush()
        self.server.hold_entered.set()
        self.server.hold_release.wait(timeout=15.0)
        for frame in self._text_frames("_DONE")[1:]:
            self.wfile.write(frame)
            self.wfile.flush()

    def do_POST(self) -> None:
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length") or "0")
        body = json.loads(self.rfile.read(length))
        messages: list[dict[str, Any]] = body.get("messages") or []
        last_user = ""
        for msg in reversed(messages):
            if msg.get("role") == "user":
                last_user = str(msg.get("content") or "")
                break
        tool_ids = {
            str(m.get("tool_call_id") or "")
            for m in messages
            if m.get("role") == "tool"
        }

        if "V2_HOLD_SLOT" in last_user:
            with self.server.lock:
                self.server.calls.append("V2_HOLD_SLOT")
            self._handle_hold_slot()
            return

        if "V2_CHAT_READ" in last_user:
            with self.server.lock:
                self.server.calls.append("V2_CHAT_READ")
            if "call_search_1" not in tool_ids:
                self._send_stream_chunks(
                    self._tool_call_frames("call_search_1", "search_articles", {"limit": 3})
                )
            else:
                self._send_stream_chunks(self._text_frames("V2_READ_OK"))
            return

        if "V2_HITL_APPROVE" in last_user:
            with self.server.lock:
                self.server.calls.append("V2_HITL_APPROVE")
            if "call_ann_1" not in tool_ids:
                self._send_stream_chunks(
                    self._tool_call_frames(
                        "call_ann_1",
                        "admin_publish_announcement",
                        {
                            "title": "CI HITL 公告",
                            "content": "审批通过后写入全站公告。",
                        },
                    )
                )
            else:
                self._send_stream_chunks(self._text_frames("V2_PUBLISH_APPROVED"))
            return

        if "V2_HITL_REJECT" in last_user:
            with self.server.lock:
                self.server.calls.append("V2_HITL_REJECT")
            if "call_del_1" not in tool_ids:
                self._send_stream_chunks(
                    self._tool_call_frames(
                        "call_del_1",
                        "admin_delete_records",
                        {"resource": "article", "ids": [self.server.draft_article_id]},
                    )
                )
            else:
                self._send_stream_chunks(self._text_frames("V2_DELETE_REJECTED"))
            return

        self.send_error(400, f"Unexpected test prompt: {last_user[:80]}")


def _replace_db(dsn: str, db_name: str) -> str:
    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, f"/{db_name}", parts.query, parts.fragment))


@contextmanager
def _isolated_databases(admin_dsn: str) -> Iterator[tuple[str, str]]:
    suffix = secrets.token_hex(6)
    blog_db = f"ci_v2_blog_{suffix}"
    agent_db = f"ci_v2_ckpt_{suffix}"
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        for name in (blog_db, agent_db):
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield _replace_db(admin_dsn, blog_db), _replace_db(admin_dsn, agent_db)
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            for name in (blog_db, agent_db):
                conn.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = %s AND pid <> pg_backend_pid()",
                    (name,),
                )
                conn.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name)))


def _schema_sql(path: Path, database: str) -> str:
    migration = path.read_text(encoding="utf-8")
    if path.name == "0000_schema.sql":
        target = """ALTER DATABASE "saudade_blog" SET timezone TO 'Asia/Shanghai';"""
        if target in migration:
            replacement = (
                sql.SQL("ALTER DATABASE {} SET timezone TO 'Asia/Shanghai';")
                .format(sql.Identifier(database))
                .as_string()
            )
            migration = migration.replace(target, replacement, 1)
    return migration


def _bootstrap_blog_schema(blog_dir: Path, blog_dsn: str) -> None:
    files = subprocess.check_output(
        [sys.executable, "scripts/migration/pg/ci_schema_files.py"],
        cwd=blog_dir,
        text=True,
    ).splitlines()
    parts = urlsplit(blog_dsn)
    sql_env = {
        **os.environ,
        "PGHOST": parts.hostname or "127.0.0.1",
        "PGPORT": str(parts.port or 5432),
        "PGUSER": parts.username or "postgres",
        "PGPASSWORD": parts.password or "",
        "PGDATABASE": parts.path.lstrip("/"),
        "PGCONNECT_TIMEOUT": "5",
    }
    for name in files:
        subprocess.run(
            ["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-f", "-"],
            input=_schema_sql(Path(name), parts.path.lstrip("/")),
            text=True,
            env=sql_env,
            check=True,
            stdout=subprocess.DEVNULL,
            timeout=30,
        )


def _spawn_process(
    stack: ExitStack,
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    log_path: Path,
) -> subprocess.Popen[bytes]:
    log_fh = stack.enter_context(log_path.open("wb"))
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=log_fh, stderr=subprocess.STDOUT)

    def _terminate() -> None:
        if proc.poll() is not None:
            return
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    stack.callback(_terminate)
    return proc


def _wait_ready(url: str, proc: subprocess.Popen[bytes], *, timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    with httpx.Client(trust_env=False, timeout=2.0) as client:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"Service exited early with rc={proc.returncode} ({url})")
            try:
                if client.get(url).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
    raise TimeoutError(f"Timed out waiting for {url}")


def _mint_user_jwt(secret: str, uid: int, role: str) -> str:
    return jwt.encode(
        {
            "sub": uid,
            "exp": int(time.time()) + 3600,
            "role": role,
            "ver": 0,
            "aud": "blog-session",
        },
        secret,
        algorithm="HS256",
    )


def _stream_sse(
    client: httpx.Client,
    url: str,
    token: str,
) -> tuple[int, list[tuple[str, dict[str, Any]]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    current_event = "message"
    data_lines: list[str] = []

    def _flush() -> None:
        nonlocal current_event, data_lines
        if not data_lines:
            current_event = "message"
            return
        raw = "\n".join(data_lines)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {"raw": raw}
        events.append((current_event, data if isinstance(data, dict) else {"value": data}))
        current_event = "message"
        data_lines = []

    with client.stream(
        "GET",
        url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    ) as resp:
        if resp.status_code != 200:
            return resp.status_code, []
        for line in resp.iter_lines():
            if line == "":
                _flush()
            elif line.startswith("event:"):
                current_event = line.removeprefix("event:").strip()
            elif line.startswith("data:"):
                data_lines.append(line.removeprefix("data:").strip())
        _flush()
    return 200, events


def _start_and_stream_run(
    client: httpx.Client,
    blog_base: str,
    token: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any], list[tuple[str, dict[str, Any]]]]:
    resp = client.post(
        f"{blog_base}/api/v1/chat/runs",
        headers={"Authorization": f"Bearer {token}"},
        json=payload,
        timeout=15.0,
    )
    if resp.status_code != 202:
        return resp.status_code, {}, []
    created = resp.json()
    run_id = str(created["run"]["run_id"])
    ev_code, events = _stream_sse(client, f"{blog_base}/api/v1/chat/runs/{run_id}/events", token)
    return ev_code, created, events


def _resume_and_stream_run(
    client: httpx.Client,
    blog_base: str,
    run_id: str,
    token: str,
    payload: dict[str, Any],
) -> tuple[int, list[tuple[str, dict[str, Any]]]]:
    resp = client.post(
        f"{blog_base}/api/v1/chat/runs/{run_id}/resume",
        headers={"Authorization": f"Bearer {token}"},
        json=payload,
        timeout=15.0,
    )
    if resp.status_code != 202:
        return resp.status_code, []
    resumed_id = str(resp.json()["run"]["run_id"])
    return _stream_sse(client, f"{blog_base}/api/v1/chat/runs/{resumed_id}/events", token)


def _seed_fixtures(blog_dsn: str) -> tuple[int, int, int]:
    with psycopg.connect(blog_dsn, autocommit=True) as conn:
        user_row = conn.execute(
            'INSERT INTO "user" (username, password, role) '
            "VALUES (%s, 'unused', 'user') RETURNING id",
            (f"ci_user_{secrets.token_hex(4)}",),
        ).fetchone()
        assert user_row is not None
        user_id = int(user_row[0])

        admin_row = conn.execute(
            'INSERT INTO "user" (username, password, role) '
            "VALUES (%s, 'unused', 'admin') RETURNING id",
            (f"ci_admin_{secrets.token_hex(4)}",),
        ).fetchone()
        assert admin_row is not None
        admin_id = int(admin_row[0])

        conn.execute(
            "INSERT INTO note (title, content, status, is_public, created_at, updated_at, user_id) "
            "VALUES ('CI Public Guide', 'Saudade v2 architecture guide.', "
            "'public', true, NOW(), NOW(), %s)",
            (admin_id,),
        )
        draft_row = conn.execute(
            "INSERT INTO note (title, content, status, is_public, created_at, updated_at, "
            "user_id) VALUES ('CI Draft Article', 'Pending approval.', 'draft', false, "
            "NOW(), NOW(), %s) RETURNING id",
            (admin_id,),
        ).fetchone()
        assert draft_row is not None
        draft_id = int(draft_row[0])
    return user_id, admin_id, draft_id


def _verify_chat_and_hitl(
    client: httpx.Client,
    blog_base: str,
    blog_dsn: str,
    user_tok: str,
    admin_tok: str,
    draft_id: int,
) -> None:
    # Contract 1: visitor Runs API SSE chat + Tier 0 read tool + settlement persistence.
    turn_id = f"ci-turn-{secrets.token_hex(4)}"
    code, created_read, ev_read = _start_and_stream_run(
        client,
        blog_base,
        user_tok,
        {"message": "V2_CHAT_READ", "client_turn_id": turn_id},
    )
    assert code == 200, f"expected 200 for chat run events, got {code}"
    names = [e for e, _ in ev_read]
    assert {"accepted", "tool_start", "tool_end", "token", "done"} <= set(names), names
    done_reply = next(d.get("reply", "") for e, d in ev_read if e == "done")
    assert "V2_READ_OK" in str(done_reply), done_reply

    read_cid = int(created_read["conversation_id"])
    rows: list[tuple[Any, ...]] = []
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        with psycopg.connect(blog_dsn) as conn:
            rows = conn.execute(
                "SELECT role, content FROM chat_history WHERE conversation_id = %s ORDER BY id",
                (read_cid,),
            ).fetchall()
        if len(rows) >= 2:
            break
        time.sleep(0.1)
    assert [r[0] for r in rows] == ["user", "assistant"], rows
    assert "V2_READ_OK" in str(rows[1][1]), rows

    # Contract 2a: HITL interrupt -> zero pre-approval write -> approve -> announcement in PG.
    code, created_int, ev_int = _start_and_stream_run(
        client,
        blog_base,
        admin_tok,
        {"message": "V2_HITL_APPROVE"},
    )
    assert code == 200
    approval_ev = next((d for e, d in ev_int if e == "approval_request"), None)
    assert approval_ev is not None, ev_int
    cid = int(created_int["conversation_id"])
    int_run_id = str(created_int["run"]["run_id"])
    proposal_id = str(approval_ev["proposal_id"])

    with psycopg.connect(blog_dsn) as conn:
        ann_before = conn.execute(
            "SELECT id FROM announcement WHERE title = %s", ("CI HITL 公告",)
        ).fetchone()
    assert ann_before is None, ann_before

    code, ev_app = _resume_and_stream_run(
        client,
        blog_base,
        int_run_id,
        admin_tok,
        {"proposal_id": proposal_id, "decision": "approve"},
    )
    assert code == 200
    assert any(e == "done" and "V2_PUBLISH_APPROVED" in str(d.get("reply")) for e, d in ev_app)
    with psycopg.connect(blog_dsn) as conn:
        ann_after = conn.execute(
            "SELECT title FROM announcement WHERE title = %s", ("CI HITL 公告",)
        ).fetchone()
    assert ann_after == ("CI HITL 公告",), ann_after

    # Contract 2b: HITL reject -> article stays intact in PG.
    code, created_del, ev_del_int = _start_and_stream_run(
        client,
        blog_base,
        admin_tok,
        {"conversation_id": cid, "message": "V2_HITL_REJECT"},
    )
    assert code == 200
    del_approval = next((d for e, d in ev_del_int if e == "approval_request"), None)
    assert del_approval is not None, ev_del_int
    code, ev_rej = _resume_and_stream_run(
        client,
        blog_base,
        str(created_del["run"]["run_id"]),
        admin_tok,
        {
            "proposal_id": str(del_approval["proposal_id"]),
            "decision": "reject",
            "feedback": "保留文章",
        },
    )
    assert code == 200
    assert any(e == "done" and "V2_DELETE_REJECTED" in str(d.get("reply")) for e, d in ev_rej)
    with psycopg.connect(blog_dsn) as conn:
        still_there = conn.execute("SELECT id FROM note WHERE id = %s", (draft_id,)).fetchone()
    assert still_there is not None, "Rejected delete must not remove article"


def _verify_admin_idempotency_and_webhook(
    client: httpx.Client,
    blog_base: str,
    agent_base: str,
    user_tok: str,
    admin_tok: str,
    rag_webhook_secret: str,
) -> None:
    # Contract 3: /api/v1/admin/{diagnostics,reports} + RBAC.
    assert (
        client.get(
            f"{blog_base}/api/v1/admin/diagnostics",
            headers={"Authorization": f"Bearer {user_tok}"},
        ).status_code
        == 403
    )
    diag = client.get(
        f"{blog_base}/api/v1/admin/diagnostics",
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert diag.status_code == 200 and "data" in diag.json(), diag.text
    rep = client.get(
        f"{blog_base}/api/v1/admin/reports",
        params={"kind": "daily", "limit": "5"},
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert rep.status_code == 200 and "data" in rep.json(), rep.text

    # Contract 4: Idempotency-Key replay + 409 conflict.
    idem_key = f"v2-stack-{secrets.token_hex(6)}"
    headers = {"Authorization": f"Bearer {admin_tok}", "Idempotency-Key": idem_key}
    r1 = client.post(f"{blog_base}/api/v1/admin/todos", headers=headers, json={"text": "CI Todo"})
    assert r1.status_code == 201, r1.text
    r2 = client.post(f"{blog_base}/api/v1/admin/todos", headers=headers, json={"text": "CI Todo"})
    assert r2.status_code == 201, r2.text
    assert r2.json()["data"]["id"] == r1.json()["data"]["id"]
    assert r2.json().get("meta", {}).get("idempotent_replay") is True
    r3 = client.post(f"{blog_base}/api/v1/admin/todos", headers=headers, json={"text": "Conflict"})
    assert r3.status_code == 409, r3.text

    # Contract 6: /internal/v1/rag/events timestamped HMAC verification.
    body = json.dumps({"event": "upsert", "article_id": 1, "updated_at": ""}).encode()
    ts = str(int(time.time()))
    bad = client.post(
        f"{agent_base}/internal/v1/rag/events",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Internal-Timestamp": ts,
            "X-Internal-Signature": "sha256=deadbeef",
        },
    )
    assert bad.status_code == 401, bad.text
    signed = f"{ts}.".encode("ascii") + body
    sig = "sha256=" + hmac.new(rag_webhook_secret.encode(), signed, hashlib.sha256).hexdigest()
    good = client.post(
        f"{agent_base}/internal/v1/rag/events",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Internal-Timestamp": ts,
            "X-Internal-Signature": sig,
        },
    )
    assert good.status_code == 200 and good.json().get("status") == "accepted", good.text

    # Contract 7: /api/v1/admin/articles draft create/read/patch + RBAC + idempotency.
    assert (
        client.post(
            f"{blog_base}/api/v1/admin/articles",
            headers={"Authorization": f"Bearer {user_tok}"},
            json={"title": "Denied", "content": "No access"},
        ).status_code
        == 403
    )
    draft_headers = {
        "Authorization": f"Bearer {admin_tok}",
        "Idempotency-Key": f"v2-draft-{secrets.token_hex(6)}",
    }
    draft_payload = {
        "title": "CI Draft Title",
        "description": "CI draft summary",
        "content": "# Intro\n\nInitial draft body.",
    }
    d1 = client.post(
        f"{blog_base}/api/v1/admin/articles", headers=draft_headers, json=draft_payload
    )
    assert d1.status_code == 201, d1.text
    created_id = int(d1.json()["data"]["id"])
    assert d1.json()["data"]["status"] == "draft"
    assert d1.json()["data"]["is_public"] is False
    d2 = client.post(
        f"{blog_base}/api/v1/admin/articles", headers=draft_headers, json=draft_payload
    )
    assert d2.status_code == 201 and int(d2.json()["data"]["id"]) == created_id
    assert d2.json().get("meta", {}).get("idempotent_replay") is True
    got = client.get(
        f"{blog_base}/api/v1/admin/articles/{created_id}",
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert got.status_code == 200 and got.json()["data"]["title"] == "CI Draft Title", got.text
    patched = client.patch(
        f"{blog_base}/api/v1/admin/articles/{created_id}",
        headers={"Authorization": f"Bearer {admin_tok}"},
        json={"title": "CI Polished Title", "content": "# Intro\n\nPolished draft body."},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["data"]["title"] == "CI Polished Title"
    assert patched.json()["data"]["is_public"] is False


def _verify_gallery_management(
    client: httpx.Client,
    blog_base: str,
    blog_dsn: str,
    user_tok: str,
    admin_tok: str,
    draft_id: int,
) -> None:
    # Contract 8: /api/v1/admin/gallery read + folder/metadata/cover/reference-protected delete.
    assert (
        client.get(
            f"{blog_base}/api/v1/admin/gallery",
            headers={"Authorization": f"Bearer {user_tok}"},
        ).status_code
        == 403
    )
    img_url = f"/api/protect/download/ci-stack-{secrets.token_hex(4)}.png"
    with psycopg.connect(blog_dsn, autocommit=True) as conn:
        row = conn.execute(
            "INSERT INTO images (image_url) VALUES (%s) RETURNING image_key",
            (img_url,),
        ).fetchone()
        assert row is not None
        img_id = int(row[0])

    admin_hdr = {"Authorization": f"Bearer {admin_tok}"}
    folder_hdr = {**admin_hdr, "Idempotency-Key": f"v2-folder-{secrets.token_hex(6)}"}
    f1 = client.post(
        f"{blog_base}/api/v1/admin/gallery/actions",
        headers=folder_hdr,
        json={"action": "create_folder", "name": "CI Album"},
    )
    assert f1.status_code == 201, f1.text
    folder_id = int(f1.json()["data"]["folder"]["id"])
    f2 = client.post(
        f"{blog_base}/api/v1/admin/gallery/actions",
        headers=folder_hdr,
        json={"action": "create_folder", "name": "CI Album"},
    )
    assert f2.status_code == 201 and f2.json().get("meta", {}).get("idempotent_replay") is True

    mv = client.post(
        f"{blog_base}/api/v1/admin/gallery/actions",
        headers=admin_hdr,
        json={"action": "move", "image_ids": [img_id], "folder_id": folder_id},
    )
    assert mv.status_code == 200 and mv.json()["data"]["changed"] is True, mv.text

    meta = client.post(
        f"{blog_base}/api/v1/admin/gallery/actions",
        headers=admin_hdr,
        json={
            "action": "update_metadata",
            "image_id": img_id,
            "display_name": "CI Cover",
            "description": "E2E test image",
            "is_favorite": True,
        },
    )
    assert meta.status_code == 200, meta.text

    snap = client.get(
        f"{blog_base}/api/v1/admin/gallery",
        headers=admin_hdr,
        params={"folder_id": folder_id, "favorite": "true", "q": "CI Cover"},
    )
    assert snap.status_code == 200, snap.text
    assert snap.json()["data"]["images"][0]["id"] == img_id

    cov = client.post(
        f"{blog_base}/api/v1/admin/gallery/actions",
        headers=admin_hdr,
        json={"action": "set_article_cover", "article_id": draft_id, "image_id": img_id},
    )
    assert cov.status_code == 200 and cov.json()["data"]["cover_url"] == img_url, cov.text

    ref_del = client.post(
        f"{blog_base}/api/v1/admin/gallery/actions",
        headers=admin_hdr,
        json={"action": "delete_images", "image_ids": [img_id]},
    )
    assert ref_del.status_code == 409, ref_del.text
    assert ref_del.json()["error"]["code"] == "image_referenced"

    nonempty = client.post(
        f"{blog_base}/api/v1/admin/gallery/actions",
        headers=admin_hdr,
        json={"action": "delete_folder", "folder_id": folder_id},
    )
    assert nonempty.status_code == 409, nonempty.text
    assert nonempty.json()["error"]["code"] == "folder_not_empty"

    with psycopg.connect(blog_dsn, autocommit=True) as conn:
        conn.execute("UPDATE note SET cover = NULL WHERE id = %s", (draft_id,))

    del_img = client.post(
        f"{blog_base}/api/v1/admin/gallery/actions",
        headers=admin_hdr,
        json={"action": "delete_images", "image_ids": [img_id]},
    )
    assert del_img.status_code == 200, del_img.text
    assert del_img.json()["data"]["cleanup_pending_ids"] == [img_id]

    del_folder = client.post(
        f"{blog_base}/api/v1/admin/gallery/actions",
        headers=admin_hdr,
        json={"action": "delete_folder", "folder_id": folder_id},
    )
    assert del_folder.status_code == 200, del_folder.text


def _verify_backpressure_and_traces(
    client: httpx.Client,
    blog_base: str,
    agent_base: str,
    user_tok: str,
    provider: SyntheticProvider,
    trace_dir: Path,
) -> None:
    # Contract 5: 429 concurrency backpressure + zero slot leak.
    holder_status: list[int] = []

    def _hold() -> None:
        with httpx.Client(trust_env=False) as c:
            code, _, _ = _start_and_stream_run(
                c, blog_base, user_tok, {"message": "V2_HOLD_SLOT"}
            )
            holder_status.append(code)

    t = threading.Thread(target=_hold, daemon=True)
    t.start()
    assert provider.hold_entered.wait(timeout=10.0), "Holder stream did not reach provider"
    try:
        busy = client.post(
            f"{blog_base}/api/v1/chat/runs",
            headers={"Authorization": f"Bearer {user_tok}"},
            json={"message": "V2_CHAT_READ"},
            timeout=10.0,
        )
        assert busy.status_code == 429, (
            f"Expected 429 on slot exhaustion, got {busy.status_code}: {busy.text}"
        )
    finally:
        provider.hold_release.set()
        t.join(timeout=15.0)
    assert holder_status == [200], holder_status

    deadline = time.monotonic() + 3.0
    health: dict[str, Any] = {}
    while time.monotonic() < deadline:
        health = client.get(f"{agent_base}/health").json()
        if health.get("dials", {}).get("chat_slots_in_use") == 0:
            break
        time.sleep(0.05)
    assert health.get("dials", {}).get("chat_slots_in_use") == 0, health

    # Verify v2 JSONL traces captured tokens, cache_read, and HITL decisions.
    rows: list[dict[str, Any]] = []
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        trace_files = list(trace_dir.rglob("v2-traces.jsonl"))
        if trace_files:
            raw_lines = trace_files[0].read_text(encoding="utf-8").splitlines()
            rows = [json.loads(line) for line in raw_lines if line]
            if len(rows) >= 6:
                break
        time.sleep(0.05)
    assert len(rows) >= 5, f"Expected >=5 trace rows, got {len(rows)}"
    assert any(r["input_tokens"] > 0 and r["cache_read_tokens"] > 0 for r in rows), rows
    assert any(
        r["kind"] in {"approval", "resume"}
        and r["hitl_decision"] == "approve"
        and any(
            tc["name"] == "admin_publish_announcement" and tc["status"] == "success"
            for tc in r["tool_calls"]
        )
        for r in rows
    ), rows
    assert any(
        r["kind"] in {"approval", "resume"}
        and r["hitl_decision"] == "reject"
        and any(
            tc["name"] == "admin_delete_records" and tc["status"] == "rejected"
            for tc in r["tool_calls"]
        )
        for r in rows
    ), rows


def _verify_provenance(blog_dir: Path, binary: Path) -> None:
    prov_path = binary.with_name("provenance.json")
    if not prov_path.is_file():
        return
    provenance = json.loads(prov_path.read_text(encoding="utf-8"))
    assert hashlib.sha256(binary.read_bytes()).hexdigest() == provenance["sha256"]
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=blog_dir, text=True).strip()
    assert head == provenance["tested_merge"]


def run(args: argparse.Namespace) -> None:
    admin_dsn = (os.environ.get("CHAT_STACK_PG_ADMIN_DSN") or "").strip()
    if not admin_dsn:
        raise RuntimeError("CHAT_STACK_PG_ADMIN_DSN is required")
    artifact_raw = os.environ.get("CHAT_STACK_ARTIFACT_DIR") or tempfile.mkdtemp(prefix="v2-stack-")
    artifact_dir = Path(artifact_raw).resolve()
    artifact_dir.mkdir(parents=True, exist_ok=True)
    blog_dir = args.blog.resolve()
    binary = args.backend.resolve()
    _verify_provenance(blog_dir, binary)

    with tempfile.TemporaryDirectory(prefix="v2-chat-stack-") as tmp, ExitStack() as stack:
        work = Path(tmp)
        trace_dir = work / "traces"
        blog_dsn, agent_dsn = stack.enter_context(_isolated_databases(admin_dsn))
        _bootstrap_blog_schema(blog_dir, blog_dsn)
        user_id, admin_id, draft_id = _seed_fixtures(blog_dsn)

        provider = SyntheticProvider(draft_article_id=draft_id)
        threading.Thread(target=provider.serve_forever, daemon=True).start()
        stack.callback(provider.server_close)
        stack.callback(provider.shutdown)
        stack.callback(
            lambda: (artifact_dir / "provider.json").write_text(
                json.dumps(provider.snapshot(), indent=2), encoding="utf-8"
            )
        )

        common = {
            k: os.environ[k]
            for k in ("PATH", "LANG", "LC_ALL", "VIRTUAL_ENV")
            if k in os.environ
        }
        assertion_secret = secrets.token_urlsafe(32)
        run_settle_secret = secrets.token_urlsafe(32)
        rag_webhook_secret = secrets.token_urlsafe(32)
        mcp_mint_secret = secrets.token_urlsafe(32)
        internal_message_secret = secrets.token_urlsafe(32)
        jwt_secret = secrets.token_urlsafe(32)
        blog_base = f"http://127.0.0.1:{RUST_PORT}"
        agent_base = f"http://127.0.0.1:{AGENT_PORT}"

        rust_env = {
            **common,
            "DATABASE_URL": blog_dsn,
            "BLOG_PORT": str(RUST_PORT),
            "JWT_SECRET": jwt_secret,
            "AGENT_ASSERTION_SECRET": assertion_secret,
            "RUN_SETTLE_SECRET": run_settle_secret,
            "RAG_WEBHOOK_SECRET": rag_webhook_secret,
            "MCP_MINT_SECRET": mcp_mint_secret,
            "INTERNAL_MESSAGE_SECRET": internal_message_secret,
            "BLOG_DELEGATION_SECRET": secrets.token_urlsafe(32),
            "AGENT_INTERNAL_BASE": agent_base,
            "AGENT_URL": f"{agent_base}/chat",
            "UPLOAD_DIR": str(work / "uploads"),
        }
        rust_proc = _spawn_process(stack, [str(binary)], work, rust_env, artifact_dir / "rust.log")
        _wait_ready(f"{blog_base}/api/health/ready", rust_proc)

        agent_env = {
            **common,
            "PYTHONPATH": str(AGENT_ROOT),
            "SAUDADE_IGNORE_ENV_FILE": "1",
            "LLM_PROVIDER": "openai",
            "OPENAI_MODEL": "gpt-4o-mini",
            "OPENAI_API_KEY": "synthetic-ci-only",
            "OPENAI_BASE_URL": f"http://127.0.0.1:{provider.server_port}/v1",
            "LLM_ENABLE_THINKING": "false",
            "AGENT_ASSERTION_SECRET": assertion_secret,
            "RUN_SETTLE_SECRET": run_settle_secret,
            "RAG_WEBHOOK_SECRET": rag_webhook_secret,
            "MCP_MINT_SECRET": mcp_mint_secret,
            "INTERNAL_MESSAGE_SECRET": internal_message_secret,
            "CHECKPOINT_DSN": agent_dsn,
            "AGENT_MAX_CONCURRENT": "1",
            "AGENT_STREAM_IDLE_TIMEOUT": "15",
            "AGENT_STREAM_TOTAL_TIMEOUT": "45",
            "BLOG_API_BASE": f"{blog_base}/api/v1/public",
            "BLOG_INTERNAL_API_BASE": f"{blog_base}/api/v1/public",
            "AGENT_ADMIN_BASE": blog_base,
            "IOT_ENABLED": "0",
            "RAG_HYBRID_ENABLED": "0",
            "TRACE_DIR": str(trace_dir),
            "RAG_VECTOR_DSN": "",
        }
        agent_cmd = [
            sys.executable,
            "-m",
            "uvicorn",
            "agent.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(AGENT_PORT),
        ]
        agent_proc = _spawn_process(stack, agent_cmd, work, agent_env, artifact_dir / "agent.log")
        _wait_ready(f"{agent_base}/ready", agent_proc)

        user_tok = _mint_user_jwt(jwt_secret, user_id, "user")
        admin_tok = _mint_user_jwt(jwt_secret, admin_id, "admin")
        with httpx.Client(trust_env=False, timeout=20.0) as client:
            _verify_chat_and_hitl(client, blog_base, blog_dsn, user_tok, admin_tok, draft_id)
            _verify_admin_idempotency_and_webhook(
                client, blog_base, agent_base, user_tok, admin_tok, rag_webhook_secret
            )
            _verify_gallery_management(client, blog_base, blog_dsn, user_tok, admin_tok, draft_id)
            _verify_backpressure_and_traces(
                client, blog_base, agent_base, user_tok, provider, trace_dir
            )

        summary = {
            "status": "passed",
            "contracts": [
                "v1_chat_runs_and_persistence",
                "v1_chat_runs_hitl_approve_reject",
                "v1_admin_diagnostics_reports_rbac",
                "v1_idempotency_replay_and_409",
                "chat_slots_429_zero_leak",
                "v1_rag_hmac_webhook",
                "v1_admin_article_draft_edit",
                "v1_admin_gallery_management",
            ],
            "provider_calls": provider.snapshot()["calls"],
        }
        (artifact_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(json.dumps(summary, ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="Run v2 cross-repo E2E contract drill.")
    parser.add_argument("--blog", type=Path, required=True, help="Path to Saudade-Blog checkout")
    parser.add_argument("--backend", type=Path, required=True, help="Path to saudade_blog_bin")
    run(parser.parse_args())


if __name__ == "__main__":
    main()
