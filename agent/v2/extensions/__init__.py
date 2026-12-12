"""Pluggable extension & MCP ecosystem for Saudade Agent v2."""

from agent.v2.extensions.mcp_client import McpToolSpec, call_mcp_tool, load_mcp_tools
from agent.v2.extensions.registry import ExtensionRegistry, V2Extension

__all__ = [
    "ExtensionRegistry",
    "McpToolSpec",
    "V2Extension",
    "call_mcp_tool",
    "load_mcp_tools",
]
