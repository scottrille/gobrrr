"""MCP server exposing gobrrr.tools to the agent over stdio. Run: python -m gobrrr.mcp_server"""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError as McpToolError

from gobrrr import tools

SERVER_NAME = "gobrrr"


def _reporting(tool: Callable[..., Any]) -> Callable[..., Any]:
    """Pass a tool's own refusals to the model in full.

    The SDK shows the model the message of its own ToolError and hides everything else as
    "Error executing tool". Without this the agent could not see why a call was refused, and
    so could not correct it.
    """

    @functools.wraps(tool)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return tool(*args, **kwargs)
        except tools.ToolError as exc:
            raise McpToolError(str(exc)) from None

    return wrapper


def build() -> MCPServer:
    server = MCPServer(
        SERVER_NAME,
        instructions="Tools for the gobrrr research system: signals, hypotheses, backtests "
        "and a simulated trading book. No real money is involved.",
    )
    for tool in tools.TOOLS:
        server.add_tool(_reporting(tool))
    return server


if __name__ == "__main__":
    build().run("stdio")
