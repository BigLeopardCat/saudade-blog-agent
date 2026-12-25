"""Tests for dynamic site tour manifest discovery and page_action(action='tour')."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from agent.v2.state import Role
from agent.v2.tools import public as public_mod
from config.settings import settings


class _DummyClient:
    async def get(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("network call not expected for tours")


def test_browse_site_tours_filters_by_role_and_reads_runtime_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest_file = tmp_path / "site-tours.json"
    manifest_file.write_text(
        json.dumps(
            {
                "manifestVersion": "2027.01.01",
                "whatsNew": {
                    "version": "2027.01.01-tokens",
                    "tourId": "feature-tokens",
                    "audience": ["visitor", "user", "admin"],
                    "title": "鱼币商城上线啦",
                    "summary": "可用钓鱼收获兑换站点小装饰。",
                },
                "tours": [
                    {
                        "id": "feature-tokens",
                        "audience": ["visitor", "user", "admin"],
                        "title": "鱼币商城导览",
                        "summary": "带你认识鱼币兑换流程。",
                    },
                    {
                        "id": "onboarding-admin",
                        "audience": ["admin"],
                        "title": "站长后台速览",
                        "summary": "仅管理员可见。",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "site_tours_file", str(manifest_file))
    monkeypatch.setattr(public_mod, "_tour_cache", None)

    visitor_md = asyncio.run(
        public_mod._run_browse_site(
            _DummyClient(), resource="tours", role=Role.VISITOR  # type: ignore[arg-type]
        )
    )
    assert "鱼币商城上线啦" in visitor_md
    assert "feature-tokens" in visitor_md
    assert "onboarding-admin" not in visitor_md

    admin_md = asyncio.run(
        public_mod._run_browse_site(
            _DummyClient(), resource="tours", role=Role.ADMIN  # type: ignore[arg-type]
        )
    )
    assert "onboarding-admin" in admin_md


def test_page_action_tour_resolves_role_and_blocks_admin_tour_for_visitors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "site_tours_file", "")
    monkeypatch.setattr(public_mod, "_tour_cache", None)

    msg, art = asyncio.run(
        public_mod._run_page_action(
            _DummyClient(),  # type: ignore[arg-type]
            action="tour",
            target="auto",
            role=Role.VISITOR,
            is_admin=False,
        )
    )
    assert "onboarding-visitor" in msg
    assert art == {"client_action": {"action": "tour", "tour_id": "onboarding-visitor"}}

    msg_forbid, art_forbid = asyncio.run(
        public_mod._run_page_action(
            _DummyClient(),  # type: ignore[arg-type]
            action="tour",
            target="onboarding-admin",
            role=Role.USER,
            is_admin=False,
        )
    )
    assert "无权" in msg_forbid
    assert art_forbid == {}

    msg_admin, art_admin = asyncio.run(
        public_mod._run_page_action(
            _DummyClient(),  # type: ignore[arg-type]
            action="tour",
            target="admin",
            role=Role.ADMIN,
            is_admin=True,
        )
    )
    assert "onboarding-admin" in msg_admin
    assert art_admin == {"client_action": {"action": "tour", "tour_id": "onboarding-admin"}}
