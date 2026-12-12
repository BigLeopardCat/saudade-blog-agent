"""Tests for daily SLO digest archival and trace retention maintenance runner."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest


def _load_maintenance_module() -> Any:
    script_path = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "trace_maintenance.py"
    spec = importlib.util.spec_from_file_location("trace_maintenance", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["trace_maintenance"] = mod
    spec.loader.exec_module(mod)
    return mod


def _sample_trace_line(thread_id: str = "u1:c1") -> str:
    return json.dumps(
        {
            "trace_id": "t1",
            "thread_id": thread_id,
            "role": "visitor",
            "kind": "stream",
            "status": "ok",
            "model": "deepseek-v4.1-flash",
            "duration_ms": 3200,
            "first_event_ms": 1100,
            "ttft_ms": 1500,
            "rounds": 1,
            "tool_calls": [{"name": "search_articles", "arg_keys": ["query"], "status": "success"}],
            "hitl_tools": [],
            "hitl_decision": None,
            "input_tokens": 2000,
            "output_tokens": 100,
            "cache_read_tokens": 1400,
            "provider_billing_source": "go",
            "provider_cost_usd": 0.0,
            "provider_list_cost_usd": 0.001,
        },
        ensure_ascii=False,
    )


def _seed_maintenance_fixture(tmp_path: Path) -> dict[str, Path]:
    trace_dir = tmp_path / "traces"
    report_dir = tmp_path / "reports"
    trace_dir.mkdir()
    report_dir.mkdir()

    # Anchor = 20261213, keep_days = 30 -> cutoff = 20261113 (< 20261113 expired).
    expired_empty = trace_dir / "20261001"
    expired_empty.mkdir()

    expired_traces = trace_dir / "20261112"
    expired_traces.mkdir()
    (expired_traces / "old.json.gz").write_bytes(b"gzdata")
    (expired_traces / "old.json.tmp").write_bytes(b"")
    (expired_traces / "old.json.1.gz").write_bytes(b"twin")
    (expired_traces / "v2-traces.jsonl").write_text(_sample_trace_line() + "\n", encoding="utf-8")

    # Expired dir containing an unknown file must keep both the unknown file and dir.
    expired_mixed = trace_dir / "20261110"
    expired_mixed.mkdir()
    (expired_mixed / "legacy.json").write_text("{}", encoding="utf-8")
    (expired_mixed / "README.keep").write_text("keep me", encoding="utf-8")

    # Non-date directory and symlinked date directory must never be touched.
    non_date = trace_dir / "notes"
    non_date.mkdir()
    (non_date / "a.json").write_text("{}", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.json").write_text("{}", encoding="utf-8")
    (trace_dir / "20260101").symlink_to(outside)

    # Boundary cutoff day (20261113) and today (20261213) must be kept.
    boundary_dir = trace_dir / "20261113"
    boundary_dir.mkdir()
    (boundary_dir / "keep.json.gz").write_bytes(b"keep")

    today_dir = trace_dir / "20261213"
    today_dir.mkdir()
    (today_dir / "v2-traces.jsonl").write_text(_sample_trace_line() + "\n", encoding="utf-8")

    old_rep = report_dir / "slo-20260801.md"
    recent_rep = report_dir / "slo-20261201.md"
    old_rep.write_text("old", encoding="utf-8")
    recent_rep.write_text("recent", encoding="utf-8")

    return {
        "trace_dir": trace_dir,
        "report_dir": report_dir,
        "expired_empty": expired_empty,
        "expired_traces": expired_traces,
        "expired_mixed": expired_mixed,
        "non_date": non_date,
        "outside": outside,
        "boundary_dir": boundary_dir,
        "today_dir": today_dir,
        "old_rep": old_rep,
        "recent_rep": recent_rep,
    }


def test_maintenance_dry_run_makes_no_mutations(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    maint = _load_maintenance_module()
    fx = _seed_maintenance_fixture(tmp_path)

    rc = maint.main(
        [
            "--trace-dir",
            str(fx["trace_dir"]),
            "--report-dir",
            str(fx["report_dir"]),
            "--date",
            "20261213",
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "dry-run"
    assert out["slo_status"] == "PASS"
    assert out["retention"]["cutoff_date"] == "20261113"
    assert out["retention"]["expired_dirs"] == 3
    assert out["retention"]["files_to_delete"] == 5
    assert out["retention"]["skipped_entries"] == 1
    assert out["retention"]["applied"] is None
    assert fx["expired_empty"].exists()
    assert fx["expired_traces"].exists()
    assert not (fx["report_dir"] / "latest.md").exists()
    assert fx["old_rep"].exists()


def test_maintenance_apply_archives_digest_and_cleans_safely(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    maint = _load_maintenance_module()
    fx = _seed_maintenance_fixture(tmp_path)

    rc = maint.main(
        [
            "--trace-dir",
            str(fx["trace_dir"]),
            "--report-dir",
            str(fx["report_dir"]),
            "--date",
            "20261213",
            "--apply",
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "apply"
    assert out["errors"] == []
    assert out["digest"]["pruned_reports"] == 1
    assert out["retention"]["applied"]["files_deleted"] == 5
    assert out["retention"]["applied"]["dirs_removed"] == 2

    assert not fx["expired_empty"].exists()
    assert not fx["expired_traces"].exists()
    assert fx["expired_mixed"].exists()
    assert not (fx["expired_mixed"] / "legacy.json").exists()
    assert (fx["expired_mixed"] / "README.keep").exists()
    assert (fx["non_date"] / "a.json").exists()
    assert (fx["outside"] / "secret.json").exists()
    assert (fx["boundary_dir"] / "keep.json.gz").exists()
    assert (fx["today_dir"] / "v2-traces.jsonl").exists()
    assert not fx["old_rep"].exists()
    assert fx["recent_rep"].exists()

    report_dir = fx["report_dir"]
    assert (report_dir / "slo-20261213.md").is_file()
    assert (report_dir / "slo-20261213.json").is_file()
    assert (report_dir / "latest.md").is_file()
    latest_json = json.loads((report_dir / "latest.json").read_text(encoding="utf-8"))
    assert latest_json["slo_status"] == "PASS"
    assert latest_json["summary"]["turns"]["total"] == 1


def test_maintenance_handles_no_data_and_slo_warn_without_failing_exit_code(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    maint = _load_maintenance_module()
    trace_dir = tmp_path / "traces"
    report_dir = tmp_path / "reports"
    trace_dir.mkdir()

    rc_empty = maint.main(
        [
            "--trace-dir",
            str(trace_dir),
            "--report-dir",
            str(report_dir),
            "--date",
            "20261213",
            "--apply",
        ]
    )
    assert rc_empty == 0
    assert "SLO_STATUS=NO_DATA" in capsys.readouterr().out

    day_dir = trace_dir / "20261213"
    day_dir.mkdir()
    (day_dir / "v2-traces.jsonl").write_text(
        json.dumps(
            {
                "thread_id": "u1:c1",
                "status": "error",
                "duration_ms": 15000,
                "ttft_ms": 6000,
                "rounds": 5,
                "input_tokens": 30000,
                "output_tokens": 100,
                "cache_read_tokens": 0,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    rc_warn = maint.main(
        [
            "--trace-dir",
            str(trace_dir),
            "--report-dir",
            str(report_dir),
            "--date",
            "20261213",
            "--apply",
        ]
    )
    assert rc_warn == 0
    assert "SLO_STATUS=WARN" in capsys.readouterr().out
