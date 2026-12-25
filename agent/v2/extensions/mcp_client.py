"""Zero-dependency Model Context Protocol (MCP) JSON-RPC 2.0 stdio bridge.

Discovers tools from any standards-compliant MCP server (`initialize` -> `tools/list`)
and exposes them as LangChain StructuredTools invoking `tools/call`.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field, create_model

MCP_PROTOCOL_VERSION = "2024-11-05"

_JSON_TYPE_MAP: dict[str, type[Any]] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
}


def _schema_to_model(tool_name: str, input_schema: Mapping[str, Any]) -> type[BaseModel]:
    """Build a flat Pydantic args_schema directly from an MCP tool's JSON Schema."""
    props = input_schema.get("properties")
    if not isinstance(props, Mapping):
        return create_model(f"McpArgs_{tool_name}")
    required = {
        str(k) for k in (input_schema.get("required") or []) if isinstance(k, str)
    }
    fields: dict[str, Any] = {}
    for prop_name, raw_spec in props.items():
        if not isinstance(prop_name, str) or not isinstance(raw_spec, Mapping):
            continue
        py_type: Any = _JSON_TYPE_MAP.get(str(raw_spec.get("type") or ""), Any)
        desc = str(raw_spec.get("description") or "")
        if prop_name in required:
            fields[prop_name] = (py_type, Field(..., description=desc))
        else:
            fields[prop_name] = (py_type | None, Field(default=None, description=desc))
    return create_model(f"McpArgs_{tool_name}", **fields)


@dataclass(frozen=True)
class McpToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]


async def _rpc_exchange(
    command: Sequence[str],
    requests: Sequence[dict[str, Any]],
    *,
    env: Mapping[str, str] | None = None,
    timeout_s: float = 10.0,
) -> list[dict[str, Any]]:
    proc = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=dict(env) if env is not None else None,
    )
    payload = "".join(json.dumps(req, ensure_ascii=False) + "\n" for req in requests).encode()
    try:
        async with asyncio.timeout(timeout_s):
            stdout, stderr = await proc.communicate(payload)
    except BaseException:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise
    if proc.returncode not in (0, None):
        err = stderr.decode("utf-8", errors="replace").strip()[:300]
        raise RuntimeError(f"MCP server exited with {proc.returncode}: {err}")

    responses: list[dict[str, Any]] = []
    for line in stdout.decode("utf-8", errors="replace").splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict) and "id" in parsed:
            responses.append(parsed)
    return responses


async def discover_mcp_tools(
    command: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    timeout_s: float = 10.0,
) -> list[McpToolSpec]:
    """Run standard MCP `initialize` + `tools/list` over stdio."""
    responses = await _rpc_exchange(
        command,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "saudade-agent-v2", "version": "2.0.0"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        ],
        env=env,
        timeout_s=timeout_s,
    )
    list_resp = next((r for r in responses if r.get("id") == 2), {})
    raw_tools = (list_resp.get("result") or {}).get("tools") or []
    specs: list[McpToolSpec] = []
    for item in raw_tools:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            specs.append(
                McpToolSpec(
                    name=item["name"],
                    description=str(item.get("description") or item["name"]),
                    input_schema=dict(item.get("inputSchema") or {}),
                )
            )
    return specs


async def call_mcp_tool(
    command: Sequence[str],
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    timeout_s: float = 15.0,
) -> str:
    """Invoke a single MCP tool via JSON-RPC `tools/call` and extract its text result."""
    responses = await _rpc_exchange(
        command,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "saudade-agent-v2", "version": "2.0.0"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": dict(arguments)},
            },
        ],
        env=env,
        timeout_s=timeout_s,
    )
    call_resp = next((r for r in responses if r.get("id") == 2), {})
    if "error" in call_resp:
        err = call_resp["error"]
        return f"MCP 工具调用失败：{err.get('message', err)}"
    result = call_resp.get("result") or {}
    blocks = result.get("content") or []
    texts = [
        str(block.get("text"))
        for block in blocks
        if isinstance(block, dict) and block.get("type") == "text" and block.get("text")
    ]
    return "\n".join(texts) if texts else json.dumps(result, ensure_ascii=False)


async def load_mcp_tools(
    command: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    env_provider: Callable[[RunnableConfig], Mapping[str, str]] | None = None,
) -> list[BaseTool]:
    """Discover MCP server tools and adapt each one into a LangChain StructuredTool."""
    specs = await discover_mcp_tools(command, env=env)
    cmd_tuple = tuple(command)
    adapted: list[BaseTool] = []
    for spec in specs:
        tool_name = spec.name
        args_model = _schema_to_model(tool_name, spec.input_schema)

        async def _invoke(
            config: RunnableConfig,
            _name: str = tool_name,
            **kwargs: Any,
        ) -> str:
            call_env = dict(env or {})
            if env_provider is not None:
                call_env.update(env_provider(config))
            cleaned = {k: v for k, v in kwargs.items() if v is not None}
            return await call_mcp_tool(
                cmd_tuple,
                _name,
                cleaned,
                env=call_env if call_env else None,
            )

        adapted.append(
            StructuredTool.from_function(
                coroutine=_invoke,
                name=tool_name,
                description=f"[MCP] {spec.description}",
                args_schema=args_model,
            )
        )
    return adapted
