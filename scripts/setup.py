"""Demo with just Python. Test a real stdio client before registering a persistent server."""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


async def check_review(command: list[str]) -> dict[str, Any]:
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    with TemporaryDirectory() as folder:
        transport = StdioTransport(command=command[0], args=command[1:], cwd=folder)
        async with Client(transport, timeout=20) as client:
            tools = {tool.name for tool in await client.list_tools()}
            if tools != {"review_linkedin_items", "demo_linkedin_inbox"}:
                raise RuntimeError("Unexpected tools in review-only mode.")
            result = (await client.call_tool("demo_linkedin_inbox", {})).data
            if [row["priority"] for row in result["items"]] != ["high", "normal", "low"]:
                raise RuntimeError("The demo inbox did not return the expected priorities.")
            example = {
                "items": [
                    {
                        "channel": row["channel"],
                        "author": row["author"],
                        "text": row["text"],
                        "direction": "inbound",
                        "group": False,
                    }
                    for row in result["items"][:2]
                ]
            }
            supplied = (await client.call_tool("review_linkedin_items", example)).data
            if supplied["received"] != 2 or not supplied["items"][0]["draft_recommended"]:
                raise RuntimeError("Could not review the supplied example.")
            return dict(result)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "target",
        nargs="?",
        default="demo",
        choices=["demo", "check", "codex", "claude", "config"],
        help="demo (default), check stdio, register a client, or print JSON",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Use the full server including account and write tools. See docs/connected.md.",
    )
    args = parser.parse_args()
    if args.full and args.target == "demo":
        parser.error("Choose check, codex, claude or config with --full.")

    # The demo also runs from an unpacked checkout with no installed packages.
    sys.path.insert(0, str(ROOT / "src"))
    from linkedin_mcp.services.review import format_sample, sample

    if args.target == "demo":
        print(format_sample(sample()))
        return 0

    if Path(sys.prefix).resolve() != (ROOT / ".venv").resolve():
        print(
            "Run this in the project with: uv run --locked python scripts/setup.py "
            + args.target
            + (" --full" if args.full else ""),
            file=sys.stderr,
        )
        return 1

    name = "linkedin" if args.full else "linkedin-review"
    module = "linkedin_mcp.main" if args.full else "linkedin_mcp.review"
    # Keep the venv's Python path. Resolving a symlink can select the system interpreter.
    command = [sys.executable, "-I", "-m", module]
    os.environ["FASTMCP_ENV_FILE"] = os.devnull
    try:
        if args.full:
            from diagnose_init import diagnose

            result = asyncio.run(diagnose())
            summary = (
                f"Full server check passed ({result['tools']} tools). "
                "Tested offline with synthetic data. Account access was not checked."
            )
        else:
            report = asyncio.run(check_review(command))
            summary = format_sample(report) + "\n\nReview-only MCP check passed."
    except Exception as exc:
        print(
            f"Local MCP check failed ({type(exc).__name__}). No client settings changed. "
            "Run uv sync --locked in this checkout and retry.",
            file=sys.stderr,
        )
        return 1

    if args.target == "config":
        print(
            json.dumps(
                {"mcpServers": {name: {"command": command[0], "args": command[1:]}}}, indent=2
            )
        )
        return 0

    print(summary)
    if args.target == "check":
        return 0

    from linkedin_mcp.cli.registration import register

    try:
        print(register(args.target, name, command))
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("Keep this folder in place. Restart your client and open a new chat.")
    if args.full:
        print("Ask for get_auth_status before using a live tool. See docs/connected.md.")
    else:
        print("Ask: Run demo_linkedin_inbox and show me who's waiting for a reply.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
