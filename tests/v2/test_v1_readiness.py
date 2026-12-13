"""Tests for v1.0 readiness evaluator and split pure-chat vs tool first-event SLO metrics."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest


def _load_module(name: str, rel_path: str) -> Any:
    path = Path(__file__).resolve().parents[2] / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_day_trace(base: Path, day: str, rows: list[dict[str, Any]]) -> None:
    day_dir = base / day
    day_dir.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n"
    (day_dir / "v2-traces.jsonl").write_text(text, encoding="utf-8")


def test_slo_splits_pure_chat_ttft_from_multi_round_tool_turns() -> None:
    slo = _load_module("trace_slo_report", "scripts/ops/trace_slo_report.py")
    rows = [
        {
            "thread_id": "u1:c1",
            "status": "ok",
            "duration_ms": 2200,
            "first_event_ms": 1800,
            "ttft_ms": 1800,
            "rounds": 1,
            "tool_calls": [],
            "input_tokens": 1500,
            "output_tokens": 40,
            "cache_read_tokens": 0,
        },
        {
            "thread_id": "u1:c1",
            "status": "ok",
            "duration_ms": 9500,
            "first_event_ms": 2100,
            "ttft_ms": 8200,
            "rounds": 3,
            "tool_calls": [
                {"name": "search_articles", "status": "success"},
                {"name": "read_article", "status": "success"},
            ],
            "input_tokens": 5000,
            "output_tokens": 200,
            "cache_read_tokens": 4200,
        },
    ]
    summary = slo.summarize_traces(rows, dates=["20261213"])
    checks = {c.name: c for c in slo.evaluate_slo(summary)}
    assert summary["latency_ms"]["ttft_chat"]["p50"] == 1800.0
    assert summary["latency_ms"]["ttft"]["p50"] == 5000.0
    assert checks["纯对话 TTFT P50"].status == "pass"
    assert checks["全量首事件 P50"].status == "pass"
    assert checks["Prompt Cache 命中率（多轮优先）"].status == "pass"


def test_v1_readiness_check_reports_not_ready_until_window_complete(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = _load_module("v1_readiness_check", "scripts/ops/v1_readiness_check.py")
    good_row = {
        "thread_id": "u1:c1",
        "status": "ok",
        "duration_ms": 2400,
        "first_event_ms": 1700,
        "ttft_ms": 1700,
        "rounds": 1,
        "tool_calls": [],
        "input_tokens": 2000,
        "output_tokens": 50,
        "cache_read_tokens": 1500,
    }
    _write_day_trace(tmp_path, "20261213", [good_row, good_row])

    # Only 1 active day out of 7 -> NOT READY (exit 1).
    rc_wait = mod.main(
        [
            "--trace-dir",
            str(tmp_path),
            "--date",
            "20261213",
            "--days",
            "7",
            "--min-days",
            "7",
            "--min-turns",
            "2",
            "--skip-live",
            "--skip-host",
            "--format",
            "json",
        ]
    )
    assert rc_wait == 1
    out_wait = json.loads(capsys.readouterr().out)
    assert out_wait["ready"] is False
    assert "active_days=1/7" in out_wait["gates"][0]["detail"]

    # Fill remaining 6 days -> READY (exit 0).
    for day in ("20261207", "20261208", "20261209", "20261210", "20261211", "20261212"):
        _write_day_trace(tmp_path, day, [good_row])

    rc_ok = mod.main(
        [
            "--trace-dir",
            str(tmp_path),
            "--date",
            "20261213",
            "--days",
            "7",
            "--min-days",
            "7",
            "--min-turns",
            "8",
            "--skip-live",
            "--skip-host",
            "--format",
            "markdown",
        ]
    )
    assert rc_ok == 0
    md = capsys.readouterr().out
    assert "READY FOR USER v1.0 TAG APPROVAL" in md
