"""Tests for pluggable ExtensionRegistry and standalone IoT MCP JSON-RPC 2.0 server."""

from __future__ import annotations

import pathlib
import sys

import pytest

from agent.v2.client import BlogV1Client
from agent.v2.extensions.iot_mcp import IotMcpExtension
from agent.v2.extensions.mcp_client import discover_mcp_tools, load_mcp_tools
from agent.v2.extensions.registry import ExtensionRegistry
from agent.v2.extensions.scheduler import SchedulerExtension
from agent.v2.policy import build_proposal, classify_risk
from agent.v2.state import RiskTier, Role
from mcp_servers.iot import server as iot_server

IOT_SERVER = pathlib.Path(__file__).resolve().parents[2] / "mcp_servers" / "iot" / "server.py"
EXPECTED_IOT_TOOLS = [
    "iot_list_devices",
    "iot_device_telemetry",
    "iot_oled_display",
    "iot_send_command",
]


def test_extension_registry_toggle_and_role_isolation() -> None:
    client = BlogV1Client(base_url="http://blog.test")

    # Never expose an unbacked stub scheduler even when enabled=True.
    unbacked = ExtensionRegistry([SchedulerExtension(enabled=True)])
    assert unbacked.enabled_names() == []
    assert unbacked.tools_for(Role.ADMIN, client) == []

    disabled = ExtensionRegistry([SchedulerExtension(enabled=False)])
    assert disabled.enabled_names() == []
    assert disabled.tools_for(Role.ADMIN, client) == []

    async def real_dispatch(
        action: str, name: str, cron: str, prompt: str, schedule_id: str
    ) -> str:
        return f"dispatched:{action}:{name}:{cron}:{prompt}:{schedule_id}"

    enabled = ExtensionRegistry([SchedulerExtension(enabled=True, dispatcher=real_dispatch)])
    assert enabled.enabled_names() == ["dbos_scheduler"]
    assert enabled.tools_for(Role.VISITOR, client) == []
    assert enabled.tools_for(Role.ZAKO, client) == []
    admin_ext = enabled.tools_for(Role.ADMIN, client)
    assert [t.name for t in admin_ext] == [
        "manage_schedule",
        "schedule_action",
        "cancel_schedule",
    ]
    assert classify_risk("manage_schedule", {"action": "list"}) is RiskTier.TIER_0_READ
    assert classify_risk("manage_schedule", {"action": "create"}) is RiskTier.TIER_1_LOW_WRITE
    assert (
        classify_risk("schedule_action", {"action_kind": "publish_announcement"})
        is RiskTier.TIER_2_HIGH_WRITE
    )
    assert classify_risk("cancel_schedule", {"schedule_id": "sc_1"}) is RiskTier.TIER_2_HIGH_WRITE


@pytest.mark.anyio
async def test_iot_mcp_server_jsonrpc_discovery_and_validation() -> None:
    cmd = (sys.executable, str(IOT_SERVER))
    specs = await discover_mcp_tools(cmd)
    assert [s.name for s in specs] == EXPECTED_IOT_TOOLS

    tools = {t.name: t for t in await load_mcp_tools(cmd)}
    assert set(tools) == set(EXPECTED_IOT_TOOLS)

    # Flat Pydantic schema accepts top-level args directly and validates device_id.
    err_text = await tools["iot_oled_display"].ainvoke({"device_id": "bad/id!", "text": "hi"})
    assert "valid device_id" in err_text

    # Extension mounts IoT tools only for authenticated callers when enabled.
    ext = IotMcpExtension(enabled=True, command=cmd)
    assert await ext.discover() == len(EXPECTED_IOT_TOOLS)
    client = BlogV1Client(base_url="http://blog.test")
    assert ext.build_tools(Role.VISITOR, client) == []
    assert ext.build_tools(Role.ZAKO, client) == []
    assert [t.name for t in ext.build_tools(Role.USER, client)] == EXPECTED_IOT_TOOLS
    assert [t.name for t in ext.build_tools(Role.ADMIN, client)] == EXPECTED_IOT_TOOLS


def test_iot_oled_payload_matches_hardware_protocol(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, str, dict | None]] = []

    def fake_request(method: str, path: str, body: dict | None = None) -> str:
        sent.append((method, path, body))
        return '{"ok": true}'

    monkeypatch.setattr(iot_server, "_gateway_request", fake_request)

    resp = iot_server.handle_rpc(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {
                "name": "iot_oled_display",
                "arguments": {"device_id": "desk_1", "text": "Hello OLED"},
            },
        }
    )
    assert resp is not None
    assert "result" in resp
    assert sent == [("PUT", "/api/devices/desk_1/cmd", {"type": "display", "text": "Hello OLED"})]

    # Verify policy risk tiers & readable Chinese HITL proposal for hardware commands.
    assert classify_risk("iot_list_devices", {}) is RiskTier.TIER_0_READ
    assert classify_risk("iot_device_telemetry", {"device_id": "desk_1"}) is RiskTier.TIER_0_READ
    assert classify_risk("iot_oled_display", {"device_id": "desk_1"}) is RiskTier.TIER_1_LOW_WRITE
    assert (
        classify_risk("iot_send_command", {"device_id": "desk_1", "command_type": "restart"})
        is RiskTier.TIER_2_HIGH_WRITE
    )
    proposal = build_proposal(
        [
            {
                "id": "iot1",
                "name": "iot_send_command",
                "args": {"device_id": "desk_1", "command_type": "restart"},
            }
        ]
    ).to_dict()
    assert "下发设备硬件指令" in proposal["title"]
    assert any(
        f["label"] == "目标设备" and f["value"] == "desk_1"
        for f in proposal["items"][0]["fields"]
    )
