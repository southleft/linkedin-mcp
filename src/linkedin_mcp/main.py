"""
LinkedIn MCP Server entry point.

Starts the MCP server with the configured transport.
FastMCP handles lifespan management automatically via the lifespan parameter in server.py.
"""

import os
import sys


def main(*, stdio: bool = False) -> None:
    """Keep client registrations on stdio regardless of the host's working directory."""
    if stdio:
        os.environ["FASTMCP_ENV_FILE"] = os.devnull
    try:
        from linkedin_mcp.server import mcp

        if stdio:
            mcp.run(transport="stdio", show_banner=False)
        else:
            mcp.run()
    except KeyboardInterrupt:
        print("\nServer stopped by user", file=sys.stderr)
        sys.exit(0)
    except Exception as e:
        print(f"Server error ({type(e).__name__}). Check the local settings.", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main(stdio=True)
