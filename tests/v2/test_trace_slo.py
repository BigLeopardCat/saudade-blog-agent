"""Tests for v2 trace capture (HITL, billing, cancellation, session) and SLO digest CLI."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langchain_core.outputs import ChatGenerationChunk

from agent.v2.router import V2Runtime, _provider_session_key, _stream_graph
from agent.v2.state import CallerIdentity, Role
from agent.v2.trace import TurnTrace, record_v2_trace
from models.cancellable import CancellableModel
from models.llm import get_llm
from models.session import current_session


def _read_single_trace(base_dir: Path) -> dict[str, Any]:
    files = list(base_dir.rglob("v2-traces.jsonl"))
    assert len(files) == 1
    data: dict[str, Any] = json.loads(files[0].read_text(encoding="utf-8").strip())
    return data


class _ToolBindableFakeModel(FakeMessagesListChatModel):
    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self


def _load_slo_module() -> Any:
    script_path = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "trace_slo_report.py"
    spec = importlib.util.spec_from_file_location("trace_slo_report", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["trace_slo_report"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_turn_trace_captures_billing_and_resumed_approval_tool_results() -> None:
    approve_trace = TurnTrace(
        thread_id="u1:c7",
        uid=1,
        role="admin",
        conversation_id=7,
        kind="approval",
        message_preview="decision=approve",
        model="deepseek-v4.1-flash",
        hitl_decision="approve",
    )
    approve_trace.record_update(
        {
            "tools": {
                "messages": [
                    ToolMessage(
                        content="已删除文章 #42",
                        name="admin_delete_article",
                        tool_call_id="call_tier2",
                        status="success",
                    )
                ]
            }
        }
    )
    approve_trace.record_update(
        {
            "agent": {
                "messages": [
                    AIMessage(
                        content="已按确认删除文章 #42。",
                        usage_metadata={
                            "input_tokens": 2000,
                            "output_tokens": 40,
                            "total_tokens": 2040,
                            "input_token_details": {"cache_read": 1600},
                        },
                        response_metadata={
                            "provider_billing": {
                                "provider_billing_source": "go",
                                "provider_cost_usd": 0.0,
                                "provider_list_cost_usd": 0.0021,
                            }
                        },
                    )
                ]
            }
        }
    )
    approve_trace.mark_token("已按确认删除文章 #42。")
    rec = approve_trace.to_record()

    assert rec["hitl_decision"] == "approve"
    assert rec["first_event_ms"] is not None
    assert rec["tool_calls"] == [
        {"name": "admin_delete_article", "arg_keys": [], "status": "success"}
    ]
    assert rec["provider_billing_source"] == "go"
    assert rec["provider_cost_usd"] == 0.0
    assert rec["provider_list_cost_usd"] == 0.0021


def test_turn_trace_marks_hitl_reject_distinct_from_tool_error() -> None:
    reject_trace = TurnTrace(
        thread_id="u1:c8",
        uid=1,
        role="admin",
        conversation_id=8,
        kind="approval",
        message_preview="decision=reject",
        model="deepseek-v4.1-flash",
        hitl_decision="reject",
    )
    reject_trace.record_update(
        {
            "approval": {
                "messages": [
                    ToolMessage(
                        content="站点正常",
                        name="admin_diagnostics",
                        tool_call_id="c_safe",
                        status="success",
                    ),
                    ToolMessage(
                        content="用户取消了本次操作，未执行任何写入。",
                        name="admin_delete_article",
                        tool_call_id="c_del",
                        status="error",
                    ),
                ]
            }
        }
    )
    rec = reject_trace.to_record()
    assert rec["hitl_decision"] == "reject"
    assert rec["tool_calls"] == [
        {"name": "admin_diagnostics", "arg_keys": [], "status": "success"},
        {"name": "admin_delete_article", "arg_keys": [], "status": "rejected"},
    ]


def test_turn_trace_fallback_token_usage_from_response_metadata() -> None:
    trace = TurnTrace(
        thread_id="u2:c1",
        uid=2,
        role="visitor",
        conversation_id=1,
        kind="stream",
        message_preview="你好",
        model="deepseek-v4.1-flash",
    )
    trace.record_update(
        {
            "agent": {
                "messages": [
                    AIMessage(
                        content="你好呀！",
                        response_metadata={
                            "token_usage": {
                                "prompt_tokens": 1000,
                                "completion_tokens": 50,
                                "prompt_cache_hit_tokens": 700,
                            }
                        },
                    )
                ]
            }
        }
    )
    rec = trace.to_record()
    assert rec["input_tokens"] == 1000
    assert rec["output_tokens"] == 50
    assert rec["cache_read_tokens"] == 700


def test_cancellable_chunk_propagates_provider_billing_to_message_metadata() -> None:
    class _Base:
        def _convert_chunk_to_generation_chunk(
            self,
            chunk: dict[str, Any],
            default_chunk_class: type,
            base_generation_info: dict[str, Any] | None,
        ) -> ChatGenerationChunk:
            return ChatGenerationChunk(
                message=AIMessageChunk(
                    content="ok", response_metadata={"model_provider": "deepseek"}
                ),
                generation_info=dict(base_generation_info or {}),
            )

    class _Harness(CancellableModel, _Base):
        @property
        def _llm_type(self) -> str:
            return "fake-cancellable"

    harness = _Harness.__new__(_Harness)
    gen = harness._convert_chunk_to_generation_chunk(
        {
            "usage": {
                "cost": 0.0,
                "opencode": {
                    "billing_source": "go",
                    "list_cost": 0.00429,
                    "allowance": 0.0025,
                },
            }
        },
        AIMessageChunk,
        {"finish_reason": "stop"},
    )
    assert gen is not None
    assert gen.generation_info is not None
    assert gen.generation_info["provider_billing"]["provider_billing_source"] == "go"
    assert gen.message.response_metadata["provider_billing"]["provider_list_cost_usd"] == 0.00429
    assert gen.message.response_metadata["model_provider"] == "deepseek"


def test_get_llm_enables_stream_usage_and_opencode_session_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from config.settings import settings
    from models.session import session_scope

    monkeypatch.setattr(settings, "llm_provider", "opencode")
    monkeypatch.setattr(settings, "opencode_api_key", "sk-test-fake")
    monkeypatch.setattr(settings, "opencode_model", "deepseek-v4.1-flash")

    with session_scope("session-hash-abc"):
        llm = get_llm()

    assert llm.stream_usage is True
    assert llm.default_headers is not None
    assert llm.default_headers["x-opencode-session"] == "session-hash-abc"


@pytest.mark.anyio
async def test_stream_graph_binds_stable_session_and_marks_cancelled_on_disconnect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from config.settings import settings

    monkeypatch.setattr(settings, "trace_dir", str(tmp_path))
    observed_sessions: list[str | None] = []

    def _model_factory() -> _ToolBindableFakeModel:
        observed_sessions.append(current_session())
        return _ToolBindableFakeModel(responses=[AIMessage(content="hello")])

    caller = CallerIdentity(uid=9, role=Role.VISITOR, delegation_token="", conversation_id=42)
    runtime = V2Runtime(model_factory=_model_factory, semantic_search=lambda _q, _k: [])

    stream = _stream_graph(
        runtime,
        caller,
        {"messages": []},
        kind="stream",
        message_preview="测试断流",
    )
    first_frame = await anext(stream)
    assert "accepted" in first_frame
    assert observed_sessions == [_provider_session_key(caller)]
    assert current_session() is None

    with pytest.raises(asyncio.CancelledError):
        await stream.athrow(asyncio.CancelledError())

    row = _read_single_trace(tmp_path)
    assert row["status"] == "cancelled"
    assert row["thread_id"] == caller.thread_id

    # Also verify Starlette's `aclose()` (GeneratorExit) path records cancelled cleanly.
    close_dir = tmp_path / "aclose"
    monkeypatch.setattr(settings, "trace_dir", str(close_dir))
    stream2 = _stream_graph(
        runtime,
        caller,
        {"messages": []},
        kind="stream",
        message_preview="测试客户端关闭连接",
    )
    assert "accepted" in await anext(stream2)
    await stream2.aclose()
    row2 = _read_single_trace(close_dir)
    assert row2["status"] == "cancelled"
    assert row2["thread_id"] == caller.thread_id


def test_provider_session_key_partitions_by_uid_role_and_conversation() -> None:
    a = CallerIdentity(uid=1, role=Role.ADMIN, delegation_token="", conversation_id=10)
    b = CallerIdentity(uid=1, role=Role.USER, delegation_token="", conversation_id=10)
    c = CallerIdentity(uid=2, role=Role.ADMIN, delegation_token="", conversation_id=10)
    assert _provider_session_key(a) == _provider_session_key(
        CallerIdentity(uid=1, role=Role.ADMIN, delegation_token="diff", conversation_id=10)
    )
    assert _provider_session_key(a) != _provider_session_key(b)
    assert _provider_session_key(a) != _provider_session_key(c)
    assert "10" not in _provider_session_key(a) or len(_provider_session_key(a)) == 64


@pytest.mark.anyio
async def test_slo_report_cli_aggregates_metrics_and_checks_thresholds(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    slo = _load_slo_module()
    day_dir = tmp_path / "20261213"
    day_dir.mkdir(parents=True)
    trace_file = day_dir / "v2-traces.jsonl"

    rows = [
        {
            "trace_id": "t1",
            "thread_id": "u1:c1",
            "role": "visitor",
            "kind": "stream",
            "status": "ok",
            "model": "deepseek-v4.1-flash",
            "duration_ms": 3200,
            "first_event_ms": 1100,
            "ttft_ms": 1400,
            "rounds": 1,
            "tool_calls": [{"name": "search_articles", "arg_keys": ["query"], "status": "success"}],
            "hitl_tools": [],
            "hitl_decision": None,
            "input_tokens": 2000,
            "output_tokens": 120,
            "cache_read_tokens": 800,
            "provider_billing_source": "go",
            "provider_cost_usd": 0.0,
            "provider_list_cost_usd": 0.002,
        },
        {
            "trace_id": "t2",
            "thread_id": "u1:c1",
            "role": "visitor",
            "kind": "stream",
            "status": "ok",
            "model": "deepseek-v4.1-flash",
            "duration_ms": 4100,
            "first_event_ms": 1300,
            "ttft_ms": 1800,
            "rounds": 2,
            "tool_calls": [{"name": "get_article", "arg_keys": ["id"], "status": "success"}],
            "hitl_tools": [],
            "hitl_decision": None,
            "input_tokens": 3000,
            "output_tokens": 180,
            "cache_read_tokens": 2400,
            "provider_billing_source": "go",
            "provider_cost_usd": 0.0,
            "provider_list_cost_usd": 0.0015,
        },
        {
            "trace_id": "t3",
            "thread_id": "u9:c2",
            "role": "admin",
            "kind": "stream",
            "status": "interrupted",
            "model": "deepseek-v4.1-flash",
            "duration_ms": 1900,
            "first_event_ms": 1850,
            "ttft_ms": None,
            "rounds": 1,
            "tool_calls": [
                {"name": "admin_delete_article", "arg_keys": ["id"], "status": "pending"}
            ],
            "hitl_tools": ["admin_delete_article"],
            "hitl_decision": None,
            "input_tokens": 2500,
            "output_tokens": 60,
            "cache_read_tokens": 1800,
        },
        {
            "trace_id": "t4",
            "thread_id": "u9:c2",
            "role": "admin",
            "kind": "approval",
            "status": "ok",
            "model": "deepseek-v4.1-flash",
            "duration_ms": 2800,
            "first_event_ms": 1200,
            "ttft_ms": 1500,
            "rounds": 1,
            "tool_calls": [{"name": "admin_delete_article", "arg_keys": [], "status": "rejected"}],
            "hitl_tools": [],
            "hitl_decision": "reject",
            "input_tokens": 2800,
            "output_tokens": 50,
            "cache_read_tokens": 2200,
        },
        {
            "trace_id": "t5",
            "thread_id": "u3:c3",
            "role": "visitor",
            "kind": "stream",
            "status": "cancelled",
            "model": "deepseek-v4.1-flash",
            "duration_ms": 900,
            "first_event_ms": None,
            "ttft_ms": None,
            "rounds": 0,
            "tool_calls": [],
            "hitl_tools": [],
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
        },
    ]
    payload_lines = [json.dumps(r, ensure_ascii=False) for r in rows]
    payload_lines.append("{malformed json line")
    trace_file.write_text("\n".join(payload_lines) + "\n", encoding="utf-8")

    rc = slo.main(
        [
            "--trace-dir",
            str(tmp_path),
            "--date",
            "20261213",
            "--days",
            "1",
            "--format",
            "json",
            "--check-slo",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    summary = out["summary"]
    assert summary["window"]["malformed_lines"] == 1
    assert summary["turns"]["total"] == 5
    assert summary["turns"]["cancelled"] == 1
    assert summary["turns"]["non_error_rate"] == 1.0
    assert summary["tools"]["executed"] == 2
    assert summary["tools"]["pending"] == 1
    assert summary["tools"]["rejected"] == 1
    assert summary["tools"]["success_rate"] == 1.0
    assert summary["hitl"]["triggered_turns"] == 1
    assert summary["hitl"]["rejected"] == 1
    assert summary["tokens_and_cost"]["multi_turn_cache_hit_rate"] == round(4600 / 5800, 4)
    assert summary["tokens_and_cost"]["provider_list_cost_usd_total"] == 0.0035

    # Ensure markdown and text formats render cleanly and --check-slo detects violations/empty dir.
    rc_md = slo.main(["--trace-dir", str(tmp_path), "--date", "20261213", "--format", "markdown"])
    assert rc_md == 0
    assert "SLO 验收总览" in capsys.readouterr().out

    rc_empty = slo.main(
        ["--trace-dir", str(tmp_path), "--date", "20261210", "--format", "text", "--check-slo"]
    )
    assert rc_empty == 2
    capsys.readouterr()

    # Verify failing SLO returns exit code 1.
    bad_dir = tmp_path / "20261214"
    bad_dir.mkdir()
    (bad_dir / "v2-traces.jsonl").write_text(
        json.dumps(
            {
                "thread_id": "u1:c9",
                "status": "error",
                "duration_ms": 15000,
                "ttft_ms": 6000,
                "rounds": 5,
                "tool_calls": [{"name": "search_articles", "status": "error"}],
                "input_tokens": 30000,
                "output_tokens": 100,
                "cache_read_tokens": 0,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    rc_fail = slo.main(
        ["--trace-dir", str(tmp_path), "--date", "20261214", "--format", "text", "--check-slo"]
    )
    assert rc_fail == 1
    assert "[FAIL]" in capsys.readouterr().out


@pytest.mark.anyio
async def test_record_v2_trace_still_writes_expected_keys(tmp_path: Path) -> None:
    trace = TurnTrace(
        thread_id="u1:c100",
        uid=1,
        role="visitor",
        conversation_id=100,
        kind="stream",
        message_preview="第一行\n第二行",
        model="deepseek-v4.1-flash",
    )
    trace.mark_token("你好")
    await record_v2_trace(trace, base_dir=tmp_path)
    row = _read_single_trace(tmp_path)
    assert row["message_preview"] == "第一行 第二行"
    assert row["first_event_ms"] is not None
    assert row["ttft_ms"] is not None
