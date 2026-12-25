"""Model Context Protocol (MCP) stdio bridge powered by official `mcp` + `langchain-mcp-adapters`.

Discovers tools from any standards-compliant MCP server via `mcp.ClientSession`
and exposes them as LangChain tools compatible with LangGraph.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from langchain_mcp_adapters.sessions import StdioConnection
from langchain_mcp_adapters.tools import convert_mcp_tool_to_langchain_tool
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import Tool as McpSdkTool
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


def _server_params(
    command: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
) -> StdioServerParameters:
    if not command:
        raise ValueError("MCP command must not be empty")
    return StdioServerParameters(
        command=command[0],
        args=list(command[1:]),
        env=dict(env) if env is not None else None,
    )


async def discover_mcp_tools(
    command: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    timeout_s: float = 10.0,
) -> list[McpToolSpec]:
    """Run standard MCP `initialize` + `tools/list` via official `mcp.ClientSession`."""
    params = _server_params(command, env=env)
    async with (
        asyncio.timeout(timeout_s),
        stdio_client(params) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        listed = await session.list_tools()
    return [
        McpToolSpec(
            name=tool.name,
            description=str(tool.description or tool.name),
            input_schema=dict(tool.inputSchema or {}),
        )
        for tool in listed.tools
    ]


async def call_mcp_tool(
    command: Sequence[str],
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    timeout_s: float = 15.0,
) -> str:
    """Invoke a single MCP tool via official `mcp.ClientSession.call_tool`."""
    params = _server_params(command, env=env)
    async with (
        asyncio.timeout(timeout_s),
        stdio_client(params) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        result = await session.call_tool(tool_name, arguments=dict(arguments))
    texts = [
        str(getattr(block, "text", ""))
        for block in (result.content or [])
        if getattr(block, "type", None) == "text" and getattr(block, "text", None)
    ]
    if result.isError:
        detail = "\n".join(texts) if texts else "unknown MCP tool error"
        return f"MCP 工具调用失败：{detail}"
    return "\n".join(texts) if texts else json.dumps(result.model_dump(), ensure_ascii=False)


async def load_mcp_tools(
    command: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    env_provider: Callable[[RunnableConfig], Mapping[str, str]] | None = None,
) -> list[BaseTool]:
    """Discover MCP tools and adapt them into LangChain tools via `langchain-mcp-adapters`."""
    specs = await discover_mcp_tools(command, env=env)
    cmd_tuple = tuple(command)
    adapted: list[BaseTool] = []
    for spec in specs:
        tool_name = spec.name
        if env_provider is None:
            sdk_tool = McpSdkTool(
                name=spec.name,
                description=f"[MCP] {spec.description}",
                inputSchema=spec.input_schema or {"type": "object", "properties": {}},
            )
            conn: StdioConnection = {
                "transport": "stdio",
                "command": cmd_tuple[0],
                "args": list(cmd_tuple[1:]),
            }
            if env is not None:
                conn["env"] = dict(env)
            lc_tool = convert_mcp_tool_to_langchain_tool(
                None,
                sdk_tool,
                connection=conn,
            )

            async def _invoke_adapter(
                _tool: BaseTool = lc_tool,
                **kwargs: Any,
            ) -> str:
                cleaned = {k: v for k, v in kwargs.items() if v is not None}
                raw = await _tool.ainvoke(cleaned)
                if isinstance(raw, list):
                    texts = [
                        str(b.get("text"))
                        for b in raw
                        if isinstance(b, dict) and b.get("text")
                    ]
                    return "\n".join(texts) if texts else json.dumps(raw, ensure_ascii=False)
                return str(raw)

            adapted.append(
                StructuredTool.from_function(
                    coroutine=_invoke_adapter,
                    name=tool_name,
                    description=f"[MCP] {spec.description}",
                    args_schema=_schema_to_model(tool_name, spec.input_schema),
                )
            )
            continue

        args_model = _schema_to_model(tool_name, spec.input_schema)

        async def _invoke(
            config: RunnableConfig,
            _name: str = tool_name,
            **kwargs: Any,
        ) -> str:
            call_env = dict(env or {})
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
