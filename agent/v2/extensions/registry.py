"""Lightweight extension registry keeping optional capabilities decoupled from core graph."""

from __future__ import annotations

from typing import Protocol

from langchain_core.tools import BaseTool

from agent.v2.client import BlogV1Client
from agent.v2.state import Role


class V2Extension(Protocol):
    """Contract implemented by optional v2 plugins (DBOS scheduler, gallery, MCP bridges)."""

    name: str

    def is_enabled(self) -> bool: ...

    def build_tools(self, role: Role, client: BlogV1Client) -> list[BaseTool]: ...


class ExtensionRegistry:
    """Collect enabled extension tools for a caller role without polluting core runtime."""

    def __init__(self, extensions: list[V2Extension] | None = None) -> None:
        self._extensions: list[V2Extension] = list(extensions or [])

    def register(self, extension: V2Extension) -> None:
        self._extensions.append(extension)

    def enabled_names(self) -> list[str]:
        return [ext.name for ext in self._extensions if ext.is_enabled()]

    def tools_for(self, role: Role, client: BlogV1Client) -> list[BaseTool]:
        if role is Role.ZAKO:
            return []
        collected: list[BaseTool] = []
        for ext in self._extensions:
            if ext.is_enabled():
                collected.extend(ext.build_tools(role, client))
        return collected
