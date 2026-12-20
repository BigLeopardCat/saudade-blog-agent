"""Admin high-frequency tools facade (`/api/v1/admin/*`)."""

from __future__ import annotations

from langchain_core.tools import BaseTool

from agent.v2.client import BlogV1Client
from agent.v2.tools.admin_content import build_admin_content_tools
from agent.v2.tools.admin_destructive import build_admin_destructive_tools
from agent.v2.tools.admin_gallery import build_admin_gallery_tools
from agent.v2.tools.admin_image_gen import build_admin_image_gen_tools
from agent.v2.tools.admin_ops import (
    _run_admin_moderate_support as _run_admin_moderate_support,
)
from agent.v2.tools.admin_ops import (
    build_admin_ops_tools,
)
from agent.v2.tools.admin_read import (
    _format_support_cases as _format_support_cases,
)
from agent.v2.tools.admin_read import (
    build_admin_read_tools,
)
from agent.v2.tools.admin_reports import build_admin_report_tools


def build_admin_tools(client: BlogV1Client) -> list[BaseTool]:
    """Assemble all consolidated admin tools in stable registration order."""
    return [
        *build_admin_read_tools(client),
        *build_admin_content_tools(client),
        *build_admin_ops_tools(client),
        *build_admin_destructive_tools(client),
        *build_admin_gallery_tools(client),
        *build_admin_image_gen_tools(client),
        *build_admin_report_tools(client),
    ]
