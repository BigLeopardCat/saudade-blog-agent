"""Tests for ADR-0044 structured Business Playbook KB and task micro-tour integration."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from agent.v2.state import Role
from agent.v2.tools import playbook as playbook_mod
from agent.v2.tools import public as public_mod
from config.settings import settings


class _DummyClient:
    async def get(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("network call not expected for kb/tours")


def test_playbook_search_recalls_sop_and_enforces_role_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "business_playbook_file", "")
    monkeypatch.setattr(playbook_mod, "_playbook_cache", None)

    # Logged-in user asking about quota reset gets SOP + task-uc-quota micro-tour
    user_res = asyncio.run(
        public_mod._run_browse_site(
            _DummyClient(),  # type: ignore[arg-type]
            resource="kb",
            query="对话额度用完了怎么申请重置",
            role=Role.USER,
        )
    )
    assert "quota-reset" in user_res
    assert "task-uc-quota" in user_res
    assert len(user_res) <= 900

    # Visitor must NOT receive admin-only playbook entries
    visitor_admin_probe = asyncio.run(
        public_mod._run_browse_site(
            _DummyClient(),  # type: ignore[arg-type]
            resource="kb",
            query="双击头像怎么进入管理后台审批工单",
            role=Role.VISITOR,
        )
    )
    assert "admin-shortcut" not in visitor_admin_probe
    assert "admin-support-approval" not in visitor_admin_probe

    # Admin asking about entering dashboard receives double-click shortcut + tour
    admin_res = asyncio.run(
        public_mod._run_browse_site(
            _DummyClient(),  # type: ignore[arg-type]
            resource="kb",
            query="怎么进入后台快捷键",
            role=Role.ADMIN,
        )
    )
    assert "admin-shortcut" in admin_res
    assert "双击" in admin_res


def test_playbook_hot_reloads_runtime_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pb_file = tmp_path / "business-playbook.json"
    pb_file.write_text(
        json.dumps(
            {
                "version": "2027.02.01",
                "entries": [
                    {
                        "id": "fish-token-shop",
                        "domain": "economy",
                        "audience": ["user", "admin"],
                        "triggers": ["鱼币", "代币商城", "兑换"],
                        "summary": "用钓鱼鱼币兑换限定头像框。",
                        "answer": "打开鱼币商城可按规则将鱼篓鱼获兑换为限定站内装饰。",
                        "agent_sop": "先解答兑换规则，并询问是否打开 task-token-shop 微导览。",
                        "tour_id": "task-token-shop",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "business_playbook_file", str(pb_file))
    monkeypatch.setattr(playbook_mod, "_playbook_cache", None)

    out = playbook_mod.search_business_playbook("鱼币怎么兑换", role=Role.USER)
    assert "fish-token-shop" in out
    assert "task-token-shop" in out


def test_task_micro_tour_launch_and_admin_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "site_tours_file", "")
    monkeypatch.setattr(public_mod, "_tour_cache", None)

    msg, art = asyncio.run(
        public_mod._run_page_action(
            _DummyClient(),  # type: ignore[arg-type]
            action="tour",
            target="task-uc-quota",
            role=Role.USER,
            is_admin=False,
        )
    )
    assert "task-uc-quota" in msg
    assert art == {"client_action": {"action": "tour", "tour_id": "task-uc-quota"}}

    msg_block, art_block = asyncio.run(
        public_mod._run_page_action(
            _DummyClient(),  # type: ignore[arg-type]
            action="tour",
            target="task-admin-support",
            role=Role.USER,
            is_admin=False,
        )
    )
    assert "无权" in msg_block
    assert art_block == {}


def test_playbook_schema_and_tour_manifest_contract() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    playbook_path = repo_root / "deploy" / "business-playbook.json"
    raw = json.loads(playbook_path.read_text(encoding="utf-8"))
    entries = raw.get("entries")
    assert isinstance(entries, list) and len(entries) >= 10

    valid_audiences = {"visitor", "user", "admin"}
    fallback_tours = {
        str(t["id"]): set(t.get("audience") or ())
        for t in public_mod._DEFAULT_TOUR_MANIFEST.get("tours", [])
    }
    seen_ids: set[str] = set()

    for entry in entries:
        eid = str(entry.get("id") or "").strip()
        assert eid and eid not in seen_ids, f"invalid or duplicate playbook id: {eid!r}"
        seen_ids.add(eid)
        aud = set(entry.get("audience") or ())
        assert aud and aud.issubset(valid_audiences), f"invalid audience on {eid}: {aud}"
        assert entry.get("domain") and entry.get("triggers")
        assert entry.get("summary") and entry.get("answer") and entry.get("agent_sop")

        tour_id = str(entry.get("tour_id") or "").strip()
        if tour_id:
            assert tour_id in fallback_tours, (
                f"playbook entry {eid} references unknown tour_id {tour_id!r}"
            )
            tour_aud = fallback_tours[tour_id]
            # Fail-Closed parity: a non-admin playbook entry must never point to an admin-only tour.
            if aud - {"admin"}:
                assert tour_aud - {"admin"}, (
                    f"non-admin playbook entry {eid} points to admin-only tour {tour_id}"
                )

    # Dual-repo parity guard when sibling Saudade-Blog checkout is present locally.
    sibling_tours_path = (
        repo_root.parent / "Saudade-Blog" / "frontend" / "public" / "site-tours.json"
    )
    if sibling_tours_path.is_file():
        host_raw = json.loads(sibling_tours_path.read_text(encoding="utf-8"))
        host_tours = {
            str(t["id"]): set(t.get("audience") or ()) for t in host_raw.get("tours", [])
        }
        for tid, aud in fallback_tours.items():
            assert tid in host_tours, f"fallback tour {tid!r} missing from host site-tours.json"
            assert aud == host_tours[tid], (
                f"audience mismatch for tour {tid!r}: agent={aud}, host={host_tours[tid]}"
            )


def test_playbook_covers_self_capabilities_dredge_fishing_and_admin_ops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "business_playbook_file", "")
    monkeypatch.setattr(playbook_mod, "_playbook_cache", None)

    cap_out = playbook_mod.search_business_playbook("你能做什么 权限边界", role=Role.VISITOR)
    assert "self-capabilities" in cap_out

    fish_out = playbook_mod.search_business_playbook("钓鱼怎么玩 轮盘 鱼篓", role=Role.VISITOR)
    assert "fishing-game" in fish_out
    assert "同心圆盘" in fish_out

    esc_out = playbook_mod.search_business_playbook("帮我问站长 审批 异议", role=Role.USER)
    assert "async-escalation" in esc_out

    # Admin-only ops-memory & schedules entries are visible to admin and hidden from regular users.
    user_ops = playbook_mod.search_business_playbook("ops_memory 预审白名单", role=Role.USER)
    assert "admin-ops-memory-mcp" not in user_ops
    admin_ops = playbook_mod.search_business_playbook("ops_memory 预审白名单", role=Role.ADMIN)
    assert "admin-ops-memory-mcp" in admin_ops

