#!/usr/bin/env python3
"""Standalone Model Context Protocol (MCP) Server for Saudade IoT / ESP32 OLED devices.

Implements standard MCP JSON-RPC 2.0 over stdio (`initialize`, `tools/list`, `tools/call`)
with zero third-party MCP SDK lock-in. Can be mounted by Saudade Agent v2, Claude Desktop,
Cursor, or any MCP-compatible host.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "saudade-mcp-iot", "version": "2.0.0"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "iot_list_devices",
        "description": "List authorized ESP32 OLED display devices and their online status.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "iot_oled_display",
        "description": "Display a short text message on a target ESP32 OLED screen.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string", "description": "Target device identifier."},
                "text": {"type": "string", "description": "Text to render on the OLED screen."},
            },
            "required": ["device_id", "text"],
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
        with urllib.request.urlopen(req, timeout=8) as resp:  # noqa: S310
            raw: bytes = resp.read()
            return raw.decode("utf-8", errors="replace")
    except urllib.error.URLError as exc:
        return json.dumps({"error": f"device gateway unavailable: {exc}"}, ensure_ascii=False)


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
        name = str(params.get("name") or "")
        raw_args = params.get("arguments")
        args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
        if name == "iot_list_devices":
            text = _gateway_request("GET", "/api/devices")
        elif name == "iot_oled_display":
            device_id = str(args.get("device_id") or "").strip()
            msg = str(args.get("text") or "").strip()
            if not device_id or not msg:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "device_id and text are required"},
                }
            text = _gateway_request("PUT", f"/api/devices/{device_id}/cmd", {"text": msg})
        else:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unknown tool: {name}"},
            }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"content": [{"type": "text", "text": text}]},
        }

    if req_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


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
