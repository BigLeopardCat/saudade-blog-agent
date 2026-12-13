"""Static, role-scoped tool registry for Saudade Agent v2.

Total built-in tools:
- Zako:    0
- Visitor: 4 (search_articles, read_article, browse_site, page_action)
- User:    8 (+ my_inbox, my_activity, my_action, my_support)
- Admin:  20 (+ 12 consolidated admin tools)

No `load_*_info_tools` dynamic loaders: every role receives a fixed, stable prefix
to maximize KV Prompt Cache reuse on deepseek-v4.1-flash.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from langchain_core.tools import BaseTool

from agent.v2.client import BlogV1Client
from agent.v2.state import Role
from agent.v2.tools.admin import build_admin_tools
from agent.v2.tools.me import build_me_tools
from agent.v2.tools.public import build_public_tools


def tools_for_role(
    role: Role,
    *,
    client: BlogV1Client | None = None,
    semantic_search: Callable[[str, int], list[dict[str, Any]]] | None = None,
    extra_tools: Sequence[BaseTool] = (),
    iot_enabled: bool | None = None,
) -> list[BaseTool]:
    """Return the fixed tool menu authorized for `role`."""
    if role is Role.ZAKO:
        return []
    http_client = client or BlogV1Client()
    tools: list[BaseTool] = build_public_tools(
        http_client,
        role=role,
        iot_enabled=iot_enabled,
        semantic_search=semantic_search,
    )
    if role.is_authenticated:
        tools.extend(build_me_tools(http_client))
    if role.is_admin:
        tools.extend(build_admin_tools(http_client))
    tools.extend(extra_tools)
    return tools
