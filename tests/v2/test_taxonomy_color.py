"""Tests for taxonomy ColorPicker hex validation and update actions."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from agent.v2.client import BlogV1Client
from agent.v2.tools.admin_ops import AdminManageTaxonomyArgs, build_admin_ops_tools


def test_taxonomy_args_normalizes_hex_and_rejects_named_colors() -> None:
    parsed = AdminManageTaxonomyArgs(resource="category", name="Rust", color="#ABC")
    assert parsed.color == "#aabbcc"

    parsed6 = AdminManageTaxonomyArgs(resource="tag", target_id=3, color="#D94F9A")
    assert parsed6.color == "#d94f9a"

    with pytest.raises(ValidationError):
        AdminManageTaxonomyArgs(resource="tag", name="Bad", color="red")

    with pytest.raises(ValidationError):
        AdminManageTaxonomyArgs(resource="tag", name="Alpha", color="#d94f9aff")


@pytest.mark.anyio
async def test_admin_manage_taxonomy_creates_and_updates_with_hex_color() -> None:
    seen: list[tuple[str, str, dict[str, Any]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen.append((req.method, req.url.path, body))
        if req.method == "POST":
            return httpx.Response(201, json={"ok": True, "data": {"id": 12, "name": body["name"]}})
        return httpx.Response(200, json={"ok": True, "data": {"id": 12, "name": "Rust"}})

    client = BlogV1Client(
        base_url="http://blog.local",
        transport=httpx.MockTransport(handler),
    )
    tools = {t.name: t for t in build_admin_ops_tools(client)}
    tool = tools["admin_manage_taxonomy"]
    cfg = {"configurable": {"delegation_token": "tok", "turn_id": "t-tax"}}

    out_create = await tool.ainvoke(
        {"resource": "category", "name": "Rust", "color": "#4B8F81"},
        config=cfg,
    )
    assert "编号 #12" in out_create
    assert "#4b8f81" in out_create
    assert seen[0] == (
        "POST",
        "/api/v1/admin/taxonomy/category",
        {"name": "Rust", "color": "#4b8f81", "parent_id": None},
    )

    out_update = await tool.ainvoke(
        {
            "resource": "tag",
            "target_id": 12,
            "color": "#d94f9a",
        },
        config=cfg,
    )
    assert "#d94f9a" in out_update
    assert seen[1] == (
        "PATCH",
        "/api/v1/admin/taxonomy/tag/12",
        {"name": None, "color": "#d94f9a"},
    )
    await client.aclose()


def test_site_overview_formats_taxonomy_colors_and_levels() -> None:
    from agent.v2.tools.public import _format_site_overview

    rendered = _format_site_overview(
        {
            "taxonomy": {
                "categories": [{"id": 3, "name": "后端", "color": "#3975b8"}],
                "tags": [
                    {
                        "id": 1,
                        "name": "语言",
                        "color": "#7b61a8",
                        "children": [{"id": 7, "name": "Rust", "color": "#d94f9a"}],
                    }
                ],
            }
        }
    )
    assert "后端(#3, #3975b8)" in rendered
    assert "语言(#1, level=one, #7b61a8)" in rendered
    assert "Rust(#7, level=two, #d94f9a)" in rendered
