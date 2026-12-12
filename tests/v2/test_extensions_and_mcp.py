"""Tests for pluggable ExtensionRegistry and standalone IoT MCP JSON-RPC 2.0 server."""

from __future__ import annotations

import pathlib
import sys

import pytest

from agent.v2.client import BlogV1Client
from agent.v2.extensions.mcp_client import discover_mcp_tools, load_mcp_tools
from agent.v2.extensions.registry import ExtensionRegistry
from agent.v2.extensions.scheduler import SchedulerExtension
from agent.v2.state import Role

IOT_SERVER = pathlib.Path(__file__).resolve().parents[2] / "mcp_servers" / "iot" / "server.py"


def test_extension_registry_toggle_and_role_isolation() -> None:
    client = BlogV1Client(base_url="http://blog.test")

    disabled = ExtensionRegistry([SchedulerExtension(enabled=False)])
    assert disabled.enabled_names() == []
    assert disabled.tools_for(Role.ADMIN, client) == []

    enabled = ExtensionRegistry([SchedulerExtension(enabled=True)])
    assert enabled.enabled_names() == ["dbos_scheduler"]
    assert enabled.tools_for(Role.VISITOR, client) == []
    assert enabled.tools_for(Role.ZAKO, client) == []
    admin_ext = enabled.tools_for(Role.ADMIN, client)
    assert [t.name for t in admin_ext] == ["manage_schedule"]


@pytest.mark.anyio
async def test_iot_mcp_server_jsonrpc_discovery_and_validation() -> None:
    cmd = [sys.executable, str(IOT_SERVER)]
    specs = await discover_mcp_tools(cmd)
    names = [s.name for s in specs]
    assert names == ["iot_list_devices", "iot_oled_display"]

    tools = {t.name: t for t in await load_mcp_tools(cmd)}
    assert set(tools) == {"iot_list_devices", "iot_oled_display"}

    # Missing required args returns a clean JSON-RPC error message without crashing.
    err_text = await tools["iot_oled_display"].ainvoke({"arguments": {}})
    assert "device_id and text are required" in err_text
