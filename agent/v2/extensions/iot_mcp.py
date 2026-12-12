"""IoT Device Console MCP extension bridged into Saudade Agent v2.

Discovers tools once at startup from the standalone stdio MCP server
(`mcp_servers.iot.server`) and injects each caller's scoped `delegation_token`
per invocation so device ownership isolation stays enforced end-to-end.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Mapping

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool

from agent.v2.client import BlogV1Client
from agent.v2.extensions.mcp_client import load_mcp_tools
from agent.v2.state import Role
from config.settings import settings

logger = logging.getLogger(__name__)


def _per_call_env(config: RunnableConfig) -> Mapping[str, str]:
    configurable = config.get("configurable") or {}
    token = str(configurable.get("delegation_token") or "").strip()
    env = dict(os.environ)
    env["DEVICE_SERVICE_URL"] = settings.device_service_url
    if token:
        env["IOT_DELEGATION_TOKEN"] = token
    else:
        env.pop("IOT_DELEGATION_TOKEN", None)
    return env


class IotMcpExtension:
    """Mounts `mcp_servers.iot.server` tools for authenticated callers when IoT is enabled."""

    name = "iot_mcp"

    def __init__(
        self,
        *,
        enabled: bool | None = None,
        command: tuple[str, ...] | None = None,
    ) -> None:
        self._enabled = enabled
        self._command = command or (sys.executable, "-m", "mcp_servers.iot.server")
        self._tools: list[BaseTool] = []

    def is_enabled(self) -> bool:
        flag = settings.iot_enabled if self._enabled is None else self._enabled
        return bool(flag)

    async def discover(self) -> int:
        """Run MCP `initialize` + `tools/list` once and cache LangChain tool wrappers."""
        if not self.is_enabled():
            self._tools = []
            return 0
        base_env = dict(os.environ)
        base_env["DEVICE_SERVICE_URL"] = settings.device_service_url
        try:
            self._tools = await load_mcp_tools(
                self._command,
                env=base_env,
                env_provider=_per_call_env,
            )
            logger.info(
                "[v2.iot_mcp] discovered %d MCP tools: %s",
                len(self._tools),
                [t.name for t in self._tools],
            )
            return len(self._tools)
        except Exception:  # noqa: BLE001
            logger.warning(
                "[v2.iot_mcp] MCP tool discovery failed; continuing without IoT tools",
                exc_info=True,
            )
            self._tools = []
            return 0

    def build_tools(self, role: Role, client: BlogV1Client) -> list[BaseTool]:
        _ = client
        if not self.is_enabled() or role is Role.ZAKO or not role.is_authenticated:
            return []
        return list(self._tools)
