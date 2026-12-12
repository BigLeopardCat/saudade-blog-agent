"""Tests for non-blocking v2 JSONL trace writer."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from agent.v2.trace import TurnTrace, record_v2_trace


def _load_single_trace(base_dir: Path) -> dict[str, object]:
    files = list(base_dir.rglob("v2-traces.jsonl"))
    assert len(files) == 1
    data: dict[str, object] = json.loads(files[0].read_text(encoding="utf-8").strip())
    return data


@pytest.mark.anyio
async def test_turn_trace_records_tools_tokens_and_writes_redacted_jsonl(
    tmp_path: Path,
) -> None:
    trace = TurnTrace(
        thread_id="u1:c99",
        uid=1,
        role="admin",
        conversation_id=99,
        kind="stream",
        message_preview="看看服务器状况",
        model="deepseek-v4.1-flash",
    )
    trace.record_update(
        {
            "agent": {
                "messages": [
                    AIMessage(
                        content="",
                        tool_calls=[{"id": "c1", "name": "admin_diagnostics", "args": {}}],
                        usage_metadata={
                            "input_tokens": 1200,
                            "output_tokens": 45,
                            "total_tokens": 1245,
                            "input_token_details": {"cache_read": 900},
                        },
                    )
                ]
            }
        }
    )
    trace.record_update(
        {
            "tools": {
                "messages": [
                    ToolMessage(content="ok", name="admin_diagnostics", tool_call_id="c1")
                ]
            }
        }
    )
    trace.mark_token("服务器健康。")
    await record_v2_trace(trace, base_dir=tmp_path)

    row = _load_single_trace(tmp_path)
    assert row["thread_id"] == "u1:c99"
    assert row["status"] == "ok"
    assert row["rounds"] == 1
    assert row["input_tokens"] == 1200
    assert row["cache_read_tokens"] == 900
    assert row["tool_calls"] == [{"name": "admin_diagnostics", "arg_keys": [], "status": "success"}]
    assert row["ttft_ms"] is not None
    assert "delegation" not in json.dumps(row)
