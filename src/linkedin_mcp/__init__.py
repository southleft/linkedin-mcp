"""
LinkedIn Intelligence MCP Server.

AI-powered LinkedIn analytics, content creation, and engagement automation
through the Model Context Protocol.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastmcp import FastMCP

__version__ = "0.3.0"
__author__ = "TJ Pitre"


def get_mcp() -> "FastMCP":
    """Get the MCP server instance (lazy import to avoid settings validation at import time)."""
    from linkedin_mcp.server import mcp
    return mcp


__all__ = ["get_mcp", "__version__"]
