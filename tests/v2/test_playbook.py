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
