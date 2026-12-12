"""Static, role-scoped tool registry for Saudade Agent v2.

No `load_*_info_tools` dynamic loaders: every role receives a small, fixed tool list
in deterministic order to maximize KV Prompt Cache prefix reuse.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from langchain_core.tools import BaseTool

from agent.v2.client import BlogV1Client
from agent.v2.state import Role
from agent.v2.tools.public import build_public_tools


def tools_for_role(
    role: Role,
    *,
    client: BlogV1Client | None = None,
    semantic_search: Callable[[str, int], list[dict[str, Any]]] | None = None,
    extra_tools: Sequence[BaseTool] = (),
) -> list[BaseTool]:
    """Return the fixed tool menu authorized for `role`."""
    if role is Role.ZAKO:
        return []
    http_client = client or BlogV1Client()
    tools: list[BaseTool] = build_public_tools(http_client, semantic_search=semantic_search)
    # M3 will add `build_me_tools` (for authenticated users) and `build_admin_tools` (for admins)
    # plus pluggable MCP/extension tools passed via `extra_tools`.
    tools.extend(extra_tools)
    return tools
