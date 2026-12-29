"""Tests for single-track Runs API confirmation, Langfuse Score export, and weekly sweep."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import jwt
import pytest
from langchain_core.messages import AIMessage

from agent.main import create_app
from agent.v2.observability import (
    export_langfuse_score,
    resolve_langfuse_score_config,
)
from agent.v2.runs.models import RunRecord, RunStatus
from agent.v2.runtime import V2Runtime
from agent.v2.steward.digest import run_weekly_proposal_sweep
from agent.v2.steward.store import InMemoryStewardStore
from config.settings import settings

_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _make_assertion(secret: str, *, uid: int = 1, role: str = "admin") -> str:
    return jwt.encode(
        {"sub": uid, "role": role, "aud": "agent", "delegation": "tok", "exp": 4_102_444_800},
        secret,
        algorithm="HS256",
    )


@pytest.mark.anyio
async def test_pending_confirmation_includes_run_id_and_proposal_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "test-secret-pending-confirm-32bytes!"
    monkeypatch.setattr(settings, "agent_assertion_secret", secret)

    class _FakeInterrupt:
        value = {
            "action_requests": [
                {"name": "admin_publish_announcement", "args": {"title": "维护通知"}}
            ]
        }

    class _FakeTask:
        interrupts = [_FakeInterrupt()]

    class _FakeSnapshot:
        tasks = [_FakeTask()]
        values: dict[str, Any] = {"messages": [AIMessage(content="")]}

    class _FakeGraph:
        async def aget_state(self, _config: Any) -> Any:
            return _FakeSnapshot()

    runtime = V2Runtime()
    await runtime.run_store.create_run(
        RunRecord(
            run_id="run_interrupted_99",
            thread_id="u1:c42",
            owner_uid=1,
            status=RunStatus.INTERRUPTED,
            proposal_id="prop_deadbeef1234",
        )
    )
    app = create_app()
    app.state.v2_runtime = runtime
    app.state.run_manager = runtime.run_manager
    monkeypatch.setattr("agent.v2.router._build_turn_graph", lambda _rt, _c: _FakeGraph())

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as cli:
        resp = await cli.post(
            "/tasks/confirmation",
            json={"conversation_id": 42},
            headers={"X-Agent-Assertion": _make_assertion(secret)},
        )
    assert resp.status_code == 200
    card = resp.json()["confirmation"]
    assert card["run_id"] == "run_interrupted_99"
    assert card["proposal_id"] == "prop_deadbeef1234"
    await runtime.aclose()


@pytest.mark.anyio
async def test_observability_score_records_locally_and_exports_to_langfuse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "trace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "internal_message_secret", "score-secret-1234567890")
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)

    app = create_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as cli:
        unauth = await cli.post(
            "/internal/v1/observability/score",
            json={"trace_id": "tr_abc12345", "name": "user_rating", "value": 2.0},
        )
        assert unauth.status_code == 401

        ok_local = await cli.post(
            "/internal/v1/observability/score",
            headers={"Authorization": "Bearer score-secret-1234567890"},
            json={
                "trace_id": "tr_abc12345",
                "name": "user_rating",
                "value": 2.0,
                "comment": "回答不准确 sk-secret1234567890",
            },
        )
        assert ok_local.status_code == 200
        assert ok_local.json() == {"recorded": True, "langfuse_exported": False}

    saved = (tmp_path / "feedback_scores.jsonl").read_text(encoding="utf-8")
    assert "tr_abc12345" in saved
    assert "sk-secret1234567890" not in saved

    # Now verify Langfuse push when keys are configured.
    captured: list[dict[str, Any]] = []

    def _lf_handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/api/public/scores"
        assert req.headers.get("authorization", "").startswith("Basic ")
        captured.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(200, json={"id": "sc_1"})

    cfg = resolve_langfuse_score_config(
        {
            "LANGFUSE_PUBLIC_KEY": "pk-lf-test",
            "LANGFUSE_SECRET_KEY": "sk-lf-test",
            "LANGFUSE_HOST": "https://cloud.langfuse.com",
        }
    )
    assert cfg is not None
    exported = await export_langfuse_score(
        "tr_abc12345",
        "error_feedback",
        0.0,
        comment="工具报错",
        config=cfg,
        transport=httpx.MockTransport(_lf_handler),
        base_dir=tmp_path,
    )
    assert exported is True
    assert captured[0]["traceId"] == "abc12345000000000000000000000000"
    assert captured[0]["name"] == "error_feedback"
    assert captured[0]["value"] == 0.0


@pytest.mark.anyio
async def test_weekly_proposal_sweep_creates_proposal_and_respects_cooldown(
    tmp_path: Path,
) -> None:
    day = datetime.now(_SHANGHAI).strftime("%Y%m%d")
    tfile = tmp_path / day / "v2-traces.jsonl"
    tfile.parent.mkdir(parents=True, exist_ok=True)
    tfile.write_text(
        "\n".join(
            json.dumps({"trace_id": f"err_{i}", "status": "error"}) for i in range(3)
        )
        + "\n",
        encoding="utf-8",
    )
    now_iso = datetime.now(UTC).isoformat(timespec="seconds")
    (tmp_path / "feedback_scores.jsonl").write_text(
        json.dumps({"ts": now_iso, "trace_id": "err_0", "name": "user_rating", "value": 2.0})
        + "\n",
        encoding="utf-8",
    )

    notices: list[dict[str, Any]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/internal/messages":
            notices.append(json.loads(req.content.decode("utf-8")))
            return httpx.Response(200, json={"data": {"id": 1}})
        return httpx.Response(404)

    store = InMemoryStewardStore()
    p1 = await run_weekly_proposal_sweep(
        store,
        owner_uid=1,
        trace_dir=tmp_path,
        now_ts=1_700_000_000.0,
        internal_message_secret="internal-secret-1234567890",
        backend_base="http://blog.test",
        transport=httpx.MockTransport(_handler),
    )
    assert p1 is not None
    assert p1.priority == "P1"
    assert len(notices) == 1

    # Calling again within 7 days is a no-op.
    p2 = await run_weekly_proposal_sweep(
        store,
        owner_uid=1,
        trace_dir=tmp_path,
        now_ts=1_700_100_000.0,
        internal_message_secret="internal-secret-1234567890",
        backend_base="http://blog.test",
        transport=httpx.MockTransport(_handler),
    )
    assert p2 is None
    assert len(notices) == 1
