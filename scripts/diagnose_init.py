#!/usr/bin/env python3
"""Smoke-test a fresh stdio session using synthetic inputs and isolated local state."""

import asyncio
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any


async def diagnose() -> dict[str, Any]:
    os.environ["FASTMCP_ENV_FILE"] = os.devnull
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    sample = json.loads((Path(__file__).resolve().parents[1] / "examples/inbox.json").read_text())
    with TemporaryDirectory() as home:
        transport = StdioTransport(
            command=sys.executable,
            args=["-I", "-m", "linkedin_mcp.main"],
            cwd=home,
            log_file=Path(home) / "stderr.log",
            env={
                "HOME": home,
                "USERPROFILE": home,
                "LINKEDIN_MCP_IGNORE_DOTENV": "1",
                "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
                "SESSION_COOKIE_PATH": str(Path(home) / "session_cookies.json"),
                "DATABASE_URL": "sqlite+aiosqlite:///:memory:",
                "DATABASE_ECHO": "false",
                "LINKEDIN_API_ENABLED": "false",
                "THIRDPARTY_RAPIDAPI_KEY": "",
                "FEATURE_BROWSER_FALLBACK": "false",
                "FEATURE_MESSAGING_ENABLED": "true",
                "SCHEDULER_ENABLED": "false",
                "LOG_LEVEL": "ERROR",
                "LOG_FILE": str(Path(home) / "server.log"),
            },
        )
        async with Client(transport, timeout=20) as client:
            tools = {tool.name for tool in await client.list_tools()}
            prompts = {prompt.name for prompt in await client.list_prompts()}
            required = {"review_linkedin_inbox", "review_linkedin_post", "review_comment_thread"}
            if not required <= prompts or "get_comment_replies" not in tools:
                raise RuntimeError("Missing review prompts or thread tools")
            status = (await client.call_tool("get_auth_status", {})).data
            if not status["local_only"] or status["official_api"]["authenticated"]:
                raise RuntimeError("Expected a local check with no active OAuth account")
            report = (
                await client.call_tool(
                    "check_linkedin_inbox",
                    {**sample, "conversation_limit": 0, "post_limit": 0, "record": False},
                )
            ).data
            if not report["success"] or report["recorded"] or report["summary"]["returned"] != 3:
                raise RuntimeError("Inbox demo failed")
            for name, params, confirmation in [
                ("create_post", {"text": "Preview only"}, "confirm_publish"),
                (
                    "create_comment",
                    {
                        "post_urn": "urn:li:share:123",
                        "text": "Preview only",
                        "parent_comment_urn": "urn:li:comment:(urn:li:activity:456,789)",
                    },
                    "confirm_send",
                ),
            ]:
                preview = (await client.call_tool(name, params)).data
                if preview["success"] or preview.get("confirmation_required") != confirmation:
                    raise RuntimeError(f"Unexpected preview from {name}")
            return {
                "stdio": "ok",
                "tools": len(tools),
                "prompts": len(prompts),
                "sample": report["summary"]["by_intent"],
                "recorded": report["recorded"],
                "post_and_reply_previews": "ok",
            }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(diagnose())))
