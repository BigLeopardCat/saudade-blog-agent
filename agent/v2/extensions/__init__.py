"""Pluggable extension & MCP ecosystem for Saudade Agent v2."""

from agent.v2.extensions.iot_mcp import IotMcpExtension
from agent.v2.extensions.mcp_client import McpToolSpec, call_mcp_tool, load_mcp_tools
from agent.v2.extensions.registry import ExtensionRegistry, V2Extension
from agent.v2.extensions.scheduler import SchedulerExtension

__all__ = [
    "ExtensionRegistry",
    "IotMcpExtension",
    "McpToolSpec",
    "SchedulerExtension",
    "V2Extension",
    "call_mcp_tool",
    "load_mcp_tools",
]
