"""Static, role-scoped tool registry for Saudade Agent v2.1 (ADR-0041).

Total built-in tools (split cleanly by static risk boundary):
- Zako:    0
- Visitor: 4 (search_articles, read_article, browse_site, page_action)
- User:    9 (+ my_inbox, my_activity, my_action, my_delete_notifications, my_support)
- Admin:  23 (+ 14 consolidated admin tools: 4 reads, 7 Tier 1 writes, 3 Tier 2 high-impact)
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from langchain_core.tools import BaseTool

from agent.v2.client import BlogV1Client
from agent.v2.registry import ToolRegistry
from agent.v2.state import Role
from agent.v2.tools.catalog import build_tool_registry


def tools_for_role(
    role: Role,
    *,
    client: BlogV1Client | None = None,
    semantic_search: Callable[[str, int], list[dict[str, Any]]] | None = None,
    extra_tools: Sequence[BaseTool] = (),
    iot_enabled: bool | None = None,
) -> list[BaseTool]:
    """Return the fixed tool menu authorized for `role`."""
    registry = build_tool_registry(
        role=role,
        client=client,
        semantic_search=semantic_search,
        extra_tools=extra_tools,
        iot_enabled=iot_enabled,
    )
    return registry.tools_for_role(role)


__all__ = ["ToolRegistry", "build_tool_registry", "tools_for_role"]
