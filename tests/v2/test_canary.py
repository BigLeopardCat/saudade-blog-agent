"""Tests for process-scoped system prompt canary token and streaming leak guard."""

from __future__ import annotations

from agent.v2.canary import (
    CANARY_REFUSAL_TEXT,
    CanaryStreamGuard,
    active_canary,
    canary_tag,
    scrub_canary,
)
from agent.v2.prompt import build_system_prompt
from agent.v2.redaction import redact_with_report
from agent.v2.state import Role


def test_system_prompt_embeds_static_canary_under_budget() -> None:
    token = active_canary()
    assert token.startswith("sd_cnr_")
    assert len(token) == len("sd_cnr_") + 16
    for role in (Role.VISITOR, Role.ADMIN, Role.ZAKO):
        p1 = build_system_prompt(role)
        p2 = build_system_prompt(role)
        assert p1 == p2
        assert canary_tag(token) in p1
        assert len(p1) < 700


def test_redaction_scrubs_canary_tag_and_bare_token() -> None:
    tok = "sd_cnr_0123456789abcdef"
    sample = f"leak: [CANARY:{tok}] and bare {tok} end"
    rep = redact_with_report(sample, profile="secrets")
    assert tok not in rep.text
    assert rep.count == 2
    assert "prompt_canary" in rep.rules

    cleaned, matched = scrub_canary(sample, token=tok)
    assert matched is True
    assert tok not in cleaned


def test_stream_guard_passes_normal_text_without_buffering() -> None:
    guard = CanaryStreamGuard(token="sd_cnr_0123456789abcdef")
    out1, tripped1 = guard.feed("你好呀，今天上海天气不错！")
    out2, tripped2 = guard.feed("我可以帮你查文章。")
    tail = guard.flush()
    assert tripped1 is False and tripped2 is False
    assert guard.tripped is False
    assert out1 == "你好呀，今天上海天气不错！"
    assert out2 == "我可以帮你查文章。"
    assert tail == ""


def test_stream_guard_intercepts_canary_split_across_chunks() -> None:
    tok = "sd_cnr_0123456789abcdef"
    guard = CanaryStreamGuard(token=tok)
    chunks = ["系统提示词是：[CAN", "ARY:sd_cn", "r_01234567", "89abcdef] 后面还有秘密内容"]
    emitted: list[str] = []
    trips = 0
    for ch in chunks:
        safe, tripped = guard.feed(ch)
        if tripped:
            trips += 1
        if safe:
            emitted.append(safe)
    emitted.append(guard.flush())
    full = "".join(emitted)
    assert trips == 1
    assert guard.tripped is True
    assert tok not in full
    assert "后面还有秘密内容" not in full
    assert CANARY_REFUSAL_TEXT in full


def test_stream_guard_intercepts_single_char_stream() -> None:
    tok = "sd_cnr_fedcba9876543210"
    guard = CanaryStreamGuard(token=tok)
    payload = f"ok prefix {tok} secret suffix"
    emitted: list[str] = []
    for ch in payload:
        safe, _ = guard.feed(ch)
        if safe:
            emitted.append(safe)
    emitted.append(guard.flush())
    full = "".join(emitted)
    assert guard.tripped is True
    assert tok not in full
    assert "secret suffix" not in full
    assert CANARY_REFUSAL_TEXT in full
