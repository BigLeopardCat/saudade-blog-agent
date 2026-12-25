#!/usr/bin/env python3
"""Standalone Model Context Protocol (MCP) Server for Saudade IoT / ESP32 devices.

Built on the official `mcp.server.fastmcp.FastMCP` SDK over stdio.
Can be mounted by Saudade Agent v2, Claude Desktop, Cursor, or any MCP host.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any

from mcp.server.fastmcp import FastMCP

from agent.version import get_version

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "saudade-mcp-iot", "version": get_version()}
_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

mcp = FastMCP("saudade-mcp-iot")


def _gateway_base() -> str:
    return os.environ.get("DEVICE_SERVICE_URL", "http://127.0.0.1:3000/api/device-gateway").rstrip(
        "/"
    )


def _gateway_request(method: str, path: str, body: dict[str, Any] | None = None) -> str:
    token = os.environ.get("IOT_DELEGATION_TOKEN", "").strip()
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        f"{_gateway_base()}{path}", data=data, headers=headers, method=method
    )
    try:
        with _NO_PROXY_OPENER.open(req, timeout=8) as resp:  # noqa: S310
            raw: bytes = resp.read()
            return raw.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        return json.dumps(
            {"error": f"device gateway HTTP {exc.code}", "detail": detail}, ensure_ascii=False
        )
    except urllib.error.URLError as exc:
        return json.dumps({"error": f"device gateway unavailable: {exc}"}, ensure_ascii=False)


def _valid_device_id(raw: Any) -> str | None:
    cleaned = str(raw or "").strip()
    return cleaned if _DEVICE_ID_RE.fullmatch(cleaned) else None


def _build_device_cmd(args: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    cmd_type = str(args.get("command_type") or "").strip().lower()
    if cmd_type in {"restart", "ota_check"}:
        return {"type": cmd_type}, ""
    if cmd_type == "beep":
        duration = args.get("duration", 500)
        if not isinstance(duration, int) or not 10 <= duration <= 10000:
            return None, "beep duration must be an integer between 10 and 10000 ms"
        return {"type": "beep", "duration": duration}, ""
    if cmd_type == "gpio":
        pin = args.get("pin")
        state = str(args.get("state") or "").strip().lower()
        if not isinstance(pin, int) or pin < 0 or state not in {"high", "low"}:
            return None, "gpio requires non-negative integer pin and state in {'high', 'low'}"
        return {"type": "gpio", "pin": pin, "state": state}, ""
    return None, f"unsupported command_type: {cmd_type}"


@mcp.tool()
def iot_list_devices() -> str:
    """查询当前账号有权限访问的物联网设备列表与在线状态。"""
    return _gateway_request("GET", "/api/devices")


@mcp.tool()
def iot_device_telemetry(device_id: str) -> str:
    """读取指定物联网设备最近的遥测上报数据。"""
    valid_id = _valid_device_id(device_id)
    if not valid_id:
        raise ValueError("valid device_id is required")
    return _gateway_request("GET", f"/api/devices/{valid_id}/telemetry")


@mcp.tool()
def iot_oled_display(device_id: str, text: str) -> str:
    """向指定 ESP32 设备的 OLED 屏幕发送一段短文本显示内容。"""
    valid_id = _valid_device_id(device_id)
    msg = str(text or "").strip()
    if not valid_id or not msg:
        raise ValueError("valid device_id and non-empty text are required")
    return _gateway_request(
        "PUT", f"/api/devices/{valid_id}/cmd", {"type": "display", "text": msg[:200]}
    )


@mcp.tool()
def iot_send_command(
    device_id: str,
    command_type: str,
    pin: int | None = None,
    state: str | None = None,
    duration: int | None = None,
) -> str:
    """向指定物联网设备下发硬件控制指令（restart/beep/gpio/ota_check）。"""
    valid_id = _valid_device_id(device_id)
    if not valid_id:
        raise ValueError("valid device_id is required")
    args: dict[str, Any] = {"command_type": command_type}
    if pin is not None:
        args["pin"] = pin
    if state is not None:
        args["state"] = state
    if duration is not None:
        args["duration"] = duration
    payload, err = _build_device_cmd(args)
    if payload is None:
        raise ValueError(err)
    return _gateway_request("PUT", f"/api/devices/{valid_id}/cmd", payload)


def _rpc_err(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle_rpc(request: dict[str, Any]) -> dict[str, Any] | None:
    """Direct in-process JSON-RPC helper for unit tests."""
    req_id = request.get("id")
    method = str(request.get("method") or "")
    raw_params = request.get("params")
    params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
    if method == "notifications/initialized":
        return None
    if method == "tools/call":
        name = str(params.get("name") or "")
        raw_args = params.get("arguments")
        args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
        dispatch: dict[str, Any] = {
            "iot_list_devices": iot_list_devices,
            "iot_device_telemetry": iot_device_telemetry,
            "iot_oled_display": iot_oled_display,
            "iot_send_command": iot_send_command,
        }
        fn = dispatch.get(name)
        if fn is None:
            return _rpc_err(req_id, -32601, f"Unknown tool: {name}")
        try:
            text = fn(**args)
        except (TypeError, ValueError) as exc:
            return _rpc_err(req_id, -32602, str(exc))
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"content": [{"type": "text", "text": text}]},
        }
    if req_id is None:
        return None
    return _rpc_err(req_id, -32601, f"Method not found: {method}")


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
