#!/usr/bin/env python3
"""Standalone Model Context Protocol (MCP) Server for Saudade IoT / ESP32 devices.

Implements standard MCP JSON-RPC 2.0 over stdio (`initialize`, `tools/list`, `tools/call`)
with zero third-party MCP SDK lock-in. Can be mounted by Saudade Agent v2, Claude Desktop,
Cursor, or any MCP-compatible host.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from typing import Any

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "saudade-mcp-iot", "version": "2.1.0"}
_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

TOOLS: list[dict[str, Any]] = [
    {
        "name": "iot_list_devices",
        "description": "查询当前账号有权限访问的物联网设备列表与在线状态。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "iot_device_telemetry",
        "description": "读取指定物联网设备最近的遥测上报数据。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string", "description": "目标设备编号（如 desk_1）。"},
            },
            "required": ["device_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "iot_oled_display",
        "description": "向指定 ESP32 设备的 OLED 屏幕发送一段短文本显示内容。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string", "description": "目标设备编号。"},
                "text": {"type": "string", "description": "要在 OLED 屏幕上显示的文字内容。"},
            },
            "required": ["device_id", "text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "iot_send_command",
        "description": "向指定物联网设备下发硬件控制指令（重启、蜂鸣器、GPIO 电平或检查 OTA）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string", "description": "目标设备编号。"},
                "command_type": {
                    "type": "string",
                    "description": (
                        "指令类型：restart（重启）、beep（蜂鸣器）、"
                        "gpio（引脚控制）或 ota_check（检查 OTA）。"
                    ),
                },
                "pin": {"type": "integer", "description": "gpio 指令时的引脚号（如 2）。"},
                "state": {"type": "string", "description": "gpio 电平：high 或 low。"},
                "duration": {
                    "type": "integer",
                    "description": "beep 持续毫秒数（如 500）。",
                },
            },
            "required": ["device_id", "command_type"],
            "additionalProperties": False,
        },
    },
]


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


def _handle_tool_call(req_id: Any, params: dict[str, Any]) -> dict[str, Any]:
    name = str(params.get("name") or "")
    raw_args = params.get("arguments")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}

    if name == "iot_list_devices":
        text = _gateway_request("GET", "/api/devices")
    elif name == "iot_device_telemetry":
        device_id = _valid_device_id(args.get("device_id"))
        if not device_id:
            return _rpc_err(req_id, -32602, "valid device_id is required")
        text = _gateway_request("GET", f"/api/devices/{device_id}/telemetry")
    elif name == "iot_oled_display":
        device_id = _valid_device_id(args.get("device_id"))
        msg = str(args.get("text") or "").strip()
        if not device_id or not msg:
            return _rpc_err(req_id, -32602, "valid device_id and non-empty text are required")
        text = _gateway_request(
            "PUT", f"/api/devices/{device_id}/cmd", {"type": "display", "text": msg[:200]}
        )
    elif name == "iot_send_command":
        device_id = _valid_device_id(args.get("device_id"))
        if not device_id:
            return _rpc_err(req_id, -32602, "valid device_id is required")
        payload, err = _build_device_cmd(args)
        if payload is None:
            return _rpc_err(req_id, -32602, err)
        text = _gateway_request("PUT", f"/api/devices/{device_id}/cmd", payload)
    else:
        return _rpc_err(req_id, -32601, f"Unknown tool: {name}")

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {"content": [{"type": "text", "text": text}]},
    }


def _rpc_err(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle_rpc(request: dict[str, Any]) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 request and return a response dict (or None for notifications)."""
    req_id = request.get("id")
    method = str(request.get("method") or "")
    raw_params = request.get("params")
    params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        return _handle_tool_call(req_id, params)
    if req_id is None:
        return None
    return _rpc_err(req_id, -32601, f"Method not found: {method}")


def main() -> None:
    for line in sys.stdin:
        cleaned = line.strip()
        if not cleaned:
            continue
        try:
            req = json.loads(cleaned)
        except json.JSONDecodeError:
            continue
        if not isinstance(req, dict):
            continue
        resp = handle_rpc(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
